<!-- permission_manager/public/js/pm_workflow_builder/components/SimulatorPanel.vue
     Walk a document through the workflow without touching it: a real document, or sample
     values for the fields the conditions read. Shows the path it takes to a submitted state,
     every row's condition verdict, and who would receive each approval (approval chain,
     warehouse pin or role holders, as the engine resolves them). Unsaved edits are simulated
     too. Nothing is written. -->
<script setup>
import { computed, inject, reactive, ref } from "vue";
import FrappeControl from "./FrappeControl.vue";
import { conditionFields } from "../model.js";

const store = inject("store");
const s = store.state;

const form = reactive({
	mode: "sample",
	docname: "",
	values: {},
	owner: frappe.session.user,
	start_state: "",
	as_user: "",
});
const extra = ref([]);
const adding = ref("");

const byName = computed(() => Object.fromEntries(s.docFields.map((f) => [f.fieldname, f])));

const sampleFields = computed(() => {
	const names = new Set();
	s.routes.forEach((r) => r.rows.forEach((t) => conditionFields(t.condition).forEach((n) => names.add(n))));
	extra.value.forEach((n) => names.add(n));
	names.delete("owner");
	return [...names].filter((n) => byName.value[n]).map((n) => byName.value[n]);
});

const addable = computed(() =>
	[...s.docFields]
		.filter((f) => !sampleFields.value.some((x) => x.fieldname === f.fieldname) && f.fieldname !== "owner")
		.sort((a, b) => (a.label || "").localeCompare(b.label || ""))
);

function addField() {
	if (adding.value) extra.value.push(adding.value);
	adding.value = "";
}

function dfFor(f) {
	const map = { Int: "Float", Float: "Float", Currency: "Float", Percent: "Float", Date: "Date", Datetime: "Datetime" };
	if (f.fieldtype === "Link") return { fieldname: f.fieldname, label: f.label, fieldtype: "Link", options: f.options };
	if (f.fieldtype === "Select")
		return { fieldname: f.fieldname, label: f.label, fieldtype: "Select", options: "\n" + (f.options || "") };
	if (f.fieldtype === "Check") return { fieldname: f.fieldname, label: f.label, fieldtype: "Check" };
	return { fieldname: f.fieldname, label: f.label, fieldtype: map[f.fieldtype] || "Data" };
}

const docDf = computed(() => ({
	fieldname: "docname",
	label: __("Document"),
	fieldtype: "Link",
	options: s.header.document_type,
}));
const userDf = { fieldname: "as_user", label: __("Could this user act?"), fieldtype: "Link", options: "User" };
const ownerDf = { fieldname: "owner", label: __("Created by"), fieldtype: "Link", options: "User" };

function run() {
	store.simulate(form);
}

const result = computed(() => s.sim);
const routesFrom = (state) => (result.value?.routes || []).filter((r) => r.from === state);
const verdict = (v) =>
	v === true
		? ["ok", __("true")]
		: v === false
		? ["no", __("false")]
		: v === "session"
		? ["maybe", __("depends on who acts")]
		: ["err", __("error")];
const people = (a) => {
	const names = (a.users || []).slice(0, 3).map((u) => u.full_name || u.name);
	const more = (a.count || names.length) - names.length;
	return names.join(", ") + (more > 0 ? ` +${more}` : "");
};
</script>

<template>
	<div class="pmwfb-sim">
		<div class="modes">
			<label><input v-model="form.mode" type="radio" value="sample" /> {{ __("Sample values") }}</label>
			<label><input v-model="form.mode" type="radio" value="document" /> {{ __("A real document") }}</label>
		</div>

		<template v-if="form.mode === 'document'">
			<FrappeControl :key="'doc:' + s.header.document_type" :df="docDf" :doc="form" />
		</template>
		<template v-else>
			<FrappeControl key="owner" :df="ownerDf" :doc="form" />
			<div v-if="!sampleFields.length" class="text-muted small">
				{{ __("No condition reads a field; add one below to try values.") }}
			</div>
			<FrappeControl v-for="f in sampleFields" :key="'v:' + f.fieldname" :df="dfFor(f)" :doc="form.values" />
			<div class="add-field">
				<select v-model="adding" class="form-control input-xs">
					<option value="">{{ __("Add a field...") }}</option>
					<option v-for="f in addable" :key="f.fieldname" :value="f.fieldname">{{ f.label }} ({{ f.fieldname }})</option>
				</select>
				<button class="btn btn-xs btn-default" :disabled="!adding" @click="addField">{{ __("Add") }}</button>
			</div>
		</template>

		<label class="text-muted small">{{ __("Start in") }}</label>
		<select v-model="form.start_state" class="form-control input-sm start">
			<option value="">{{ __("Where the document is (or the start state)") }}</option>
			<option v-for="st in s.states" :key="st._key" :value="st.state">{{ st.state }}</option>
		</select>
		<FrappeControl key="as_user" :df="userDf" :doc="form" />

		<div class="buttons">
			<button class="btn btn-sm btn-primary" @click="run">{{ __("Simulate") }}</button>
			<button v-if="result" class="btn btn-sm btn-default" @click="store.clearSim()">{{ __("Clear") }}</button>
		</div>
		<p v-if="s.dirty && s.canWrite" class="text-muted small">{{ __("Your unsaved changes are included.") }}</p>

		<template v-if="result">
			<div class="group">{{ __("Path") }}</div>
			<div class="path">
				<template v-for="(step, i) in result.path" :key="i">
					<span v-if="step.via" class="via">{{ step.via.action }} →</span>
					<span class="st">{{ step.state }}</span>
				</template>
			</div>
			<p v-if="result.path.length === 1" class="text-muted small">
				{{ __("No route whose condition holds leads on from here.") }}
			</p>

			<div class="group">{{ __("At each step") }}</div>
			<div v-for="step in result.path" :key="'s' + step.state" class="step">
				<div class="step-name">{{ step.state }}</div>
				<div v-if="!routesFrom(step.state).length" class="text-muted small">{{ __("No route out.") }}</div>
				<div
					v-for="r in routesFrom(step.state)"
					:key="r.from + r.action + r.to"
					class="route"
					:class="{ dead: !r.live, back: r.back }"
				>
					<div class="route-head">
						<span class="act">{{ r.action }}</span> → {{ r.to }}
						<span v-if="r.can_act === true" class="tag ok">{{ __("user can act") }}</span>
						<span v-else-if="r.can_act === false" class="tag no">{{ __("user cannot act") }}</span>
						<span v-if="!r.live" class="tag no">{{ __("closed") }}</span>
					</div>
					<div v-for="(row, i) in r.rows" :key="i" class="row-line">
						<span class="v" :class="verdict(row.result)[0]" :title="row.error || ''">{{ verdict(row.result)[1] }}</span>
						<span class="who">{{ row.approver.label }}</span>
						<span v-if="row.approver.users && row.approver.users.length" class="people">{{ people(row.approver) }}</span>
						<code v-if="row.condition" class="cond">{{ row.condition }}</code>
						<div v-if="row.error" class="err">{{ row.error }}</div>
					</div>
				</div>
			</div>
		</template>
	</div>
</template>

<style scoped>
.modes {
	display: flex;
	gap: 14px;
	margin-bottom: 8px;
	font-size: var(--text-sm);
}
.modes input {
	margin-right: 4px;
}
.add-field {
	display: flex;
	gap: 6px;
	margin-bottom: 10px;
}
.start {
	margin-bottom: 8px;
}
.buttons {
	display: flex;
	gap: 6px;
	margin: 6px 0;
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
.path {
	display: flex;
	flex-wrap: wrap;
	gap: 6px;
	align-items: center;
	font-size: var(--text-sm);
}
.path .st {
	padding: 2px 10px;
	border-radius: 12px;
	border: 1px solid var(--blue-300, #93c5fd);
	background: var(--bg-blue, #e7f1ff);
	font-weight: 600;
}
.path .via {
	color: var(--text-muted);
}
.step {
	margin-bottom: 10px;
}
.step-name {
	font-weight: 600;
	margin-bottom: 4px;
}
.route {
	border: 1px solid var(--border-color);
	border-radius: var(--border-radius-sm);
	padding: 6px;
	margin-bottom: 6px;
	font-size: var(--text-sm);
}
.route.dead {
	opacity: 0.6;
}
.route-head {
	display: flex;
	flex-wrap: wrap;
	gap: 5px;
	align-items: center;
	margin-bottom: 4px;
}
.act {
	padding: 0 6px;
	border-radius: 4px;
	background: var(--gray-600, #6b6b6b);
	color: #fff;
	font-size: var(--text-xs);
}
.route.back .act {
	background: var(--red-500, #ef4444);
}
.tag {
	font-size: 10px;
	padding: 0 5px;
	border-radius: 8px;
}
.tag.ok {
	background: var(--bg-green, #e9f8ee);
	color: var(--green-700, #15803d);
}
.tag.no {
	background: var(--bg-red, #fdecec);
	color: var(--red-600, #dc2626);
}
.row-line {
	padding: 3px 0 3px 6px;
	border-left: 2px solid var(--border-color);
	margin: 3px 0;
}
.v {
	font-size: 10px;
	font-weight: 600;
	padding: 0 5px;
	border-radius: 8px;
	margin-right: 4px;
}
.v.ok {
	background: var(--bg-green, #e9f8ee);
	color: var(--green-700, #15803d);
}
.v.no {
	background: var(--gray-100);
	color: var(--text-muted);
}
.v.maybe {
	background: var(--bg-yellow, #fff8e1);
	color: var(--yellow-700, #a16207);
}
.v.err {
	background: var(--bg-red, #fdecec);
	color: var(--red-600, #dc2626);
}
.who {
	font-weight: 500;
}
.people {
	display: block;
	color: var(--text-muted);
	font-size: var(--text-xs);
}
.cond {
	display: block;
	font-size: 11px;
	white-space: pre-wrap;
	word-break: break-word;
}
.err {
	color: var(--red-600, #dc2626);
	font-size: var(--text-xs);
}
</style>
