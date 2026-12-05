<!-- permission_manager/public/js/pm_workflow_builder/components/ConditionBuilder.vue
     Builds a row's condition from clauses ("Grand Total is greater than 500"), compiled to the
     Python the engine runs. A condition the builder did not write opens as text and is left
     exactly as it is until somebody edits it. -->
<script setup>
import { computed, inject, reactive, ref } from "vue";
import { OPERATORS, compile, kindOf, needsValue, parse } from "../conditions.js";
import FrappeControl from "./FrappeControl.vue";

const props = defineProps({
	row: { type: Object, required: true },
	readOnly: { type: Boolean, default: false },
});

const store = inject("store");
const s = store.state;

const fields = computed(() =>
	[...s.docFields].sort((a, b) => (a.label || a.fieldname).localeCompare(b.label || b.fieldname))
);
const byName = computed(() => Object.fromEntries(s.docFields.map((f) => [f.fieldname, f])));

const initial = parse(props.row.condition, byName.value);
const mode = ref(initial ? "builder" : "code");
const model = reactive(initial || { match: "all", clauses: [] });
let seq = 0;
model.clauses.forEach((c) => (c._id = ++seq));

const preview = computed(() => compile(model, byName.value));

function write() {
	props.row.condition = compile(model, byName.value);
	store.changed();
}

function addClause() {
	const first = fields.value[0];
	model.clauses.push({ _id: ++seq, field: first ? first.fieldname : "", op: "==", value: "" });
	fixOperator(model.clauses[model.clauses.length - 1]);
	write();
}

function removeClause(clause) {
	model.clauses.splice(model.clauses.indexOf(clause), 1);
	write();
}

function operatorsFor(clause) {
	return OPERATORS[kindOf(byName.value[clause.field])];
}

function fixOperator(clause) {
	const ops = operatorsFor(clause).map((o) => o[0]);
	if (!ops.includes(clause.op)) clause.op = ops[0];
	if (kindOf(byName.value[clause.field]) === "check") clause.value = "";
}

function onField(clause) {
	fixOperator(clause);
	clause.value = "";
	write();
}

function selectOptions(clause) {
	const f = byName.value[clause.field];
	if (!f || f.fieldtype !== "Select" || !f.options) return null;
	return String(f.options).split("\n");
}

function linkDf(clause) {
	const f = byName.value[clause.field];
	if (!f || f.fieldtype !== "Link" || !f.options || ["in", "not_in"].includes(clause.op)) return null;
	return { fieldname: "value", fieldtype: "Link", options: f.options, placeholder: __("Value") };
}

function toCode() {
	mode.value = "code";
}

function toBuilder() {
	const parsed = parse(props.row.condition, byName.value);
	if (!parsed) {
		frappe.show_alert({
			message: __("This expression is beyond the builder; keep editing it as text."),
			indicator: "orange",
		});
		return;
	}
	model.match = parsed.match;
	model.clauses = parsed.clauses.map((c) => ({ ...c, _id: ++seq }));
	mode.value = "builder";
}

function onCode(e) {
	props.row.condition = e.target.value;
	store.changed();
}
</script>

<template>
	<div class="pmwfb-cond">
		<div class="head">
			<span class="cond-label">{{ __("Condition") }}</span>
			<div class="mode-switch">
				<button
					class="btn btn-xs"
					:class="mode === 'builder' ? 'btn-primary' : 'btn-default'"
					@click="toBuilder"
				>
					{{ __("Builder") }}
				</button>
				<button
					class="btn btn-xs"
					:class="mode === 'code' ? 'btn-primary' : 'btn-default'"
					@click="toCode"
				>
					{{ __("Python") }}
				</button>
			</div>
		</div>

		<template v-if="mode === 'builder'">
			<div v-if="!model.clauses.length" class="text-muted small empty">
				{{ __("No condition: this row always applies.") }}
			</div>
			<div v-if="model.clauses.length > 1" class="match">
				<select v-model="model.match" class="form-control input-xs" :disabled="readOnly" @change="write">
					<option value="all">{{ __("All of these are true") }}</option>
					<option value="any">{{ __("Any of these is true") }}</option>
				</select>
			</div>
			<div v-for="clause in model.clauses" :key="clause._id" class="clause">
				<select v-model="clause.field" class="form-control input-xs" :disabled="readOnly" @change="onField(clause)">
					<option v-for="f in fields" :key="f.fieldname" :value="f.fieldname">
						{{ f.label }} ({{ f.fieldname }})
					</option>
				</select>
				<div class="row2">
					<select v-model="clause.op" class="form-control input-xs op" :disabled="readOnly" @change="write">
						<option v-for="o in operatorsFor(clause)" :key="o[0]" :value="o[0]">{{ __(o[1]) }}</option>
					</select>
					<template v-if="needsValue(clause.op)">
						<select
							v-if="selectOptions(clause) && !['in', 'not_in', 'contains', 'not_contains'].includes(clause.op)"
							v-model="clause.value"
							class="form-control input-xs val"
							:disabled="readOnly"
							@change="write"
						>
							<option v-for="o in selectOptions(clause)" :key="o" :value="o">{{ o || __("(blank)") }}</option>
						</select>
						<div v-else-if="linkDf(clause)" class="val">
							<FrappeControl
								:key="clause._id + clause.field"
								:df="linkDf(clause)"
								:doc="clause"
								:read-only="readOnly"
								only-input
								@change="write"
							/>
						</div>
						<input
							v-else
							v-model="clause.value"
							class="form-control input-xs val"
							:type="kindOf(byName[clause.field]) === 'numeric' ? 'number' : kindOf(byName[clause.field]) === 'date' ? 'date' : 'text'"
							:placeholder="['in', 'not_in'].includes(clause.op) ? __('A, B, C') : __('Value')"
							:disabled="readOnly"
							@input="write"
						/>
					</template>
					<button v-if="!readOnly" class="btn btn-xs btn-default rm" :title="__('Remove')" @click="removeClause(clause)">
						&times;
					</button>
				</div>
			</div>
			<button v-if="!readOnly" class="btn btn-xs btn-default add" @click="addClause">
				+ {{ __("Add condition") }}
			</button>
			<pre v-if="preview" class="preview">{{ preview }}</pre>
		</template>

		<template v-else>
			<textarea
				class="form-control code"
				rows="3"
				spellcheck="false"
				:value="row.condition || ''"
				:readonly="readOnly"
				:placeholder="'doc.grand_total > 500'"
				@input="onCode"
			></textarea>
			<div class="text-muted small">
				{{ __("Python, run with frappe.safe_eval: doc, frappe.db.get_value / get_list, frappe.session, frappe.utils date helpers.") }}
			</div>
		</template>
	</div>
</template>

<style scoped>
.pmwfb-cond {
	border: 1px dashed var(--border-color);
	border-radius: var(--border-radius);
	padding: 8px;
	margin-bottom: var(--margin-sm);
}
.head {
	display: flex;
	justify-content: space-between;
	align-items: center;
	margin-bottom: 6px;
}
.head .cond-label {
	font-size: var(--text-sm);
	color: var(--text-muted);
}
.mode-switch {
	flex: 0 0 auto;
	white-space: nowrap;
}
.mode-switch .btn + .btn {
	margin-left: 4px;
}
.empty {
	margin-bottom: 6px;
}
.match {
	margin-bottom: 6px;
}
.clause {
	padding: 6px;
	margin-bottom: 6px;
	background: var(--subtle-fg, var(--gray-50));
	border-radius: var(--border-radius-sm);
}
.row2 {
	display: flex;
	gap: 4px;
	margin-top: 4px;
	align-items: flex-start;
}
.row2 .op {
	flex: 0 0 42%;
}
.row2 .val {
	flex: 1 1 auto;
	min-width: 0;
}
.row2 .val :deep(.frappe-control) {
	margin-bottom: 0;
}
.row2 .rm {
	flex: 0 0 auto;
}
.add {
	margin-top: 2px;
}
.preview,
.code {
	font-family: var(--font-stack-monospace, monospace);
	font-size: var(--text-xs);
}
.preview {
	margin: 8px 0 0;
	padding: 6px;
	background: var(--gray-100, #f3f4f6);
	border-radius: var(--border-radius-sm);
	white-space: pre-wrap;
	word-break: break-word;
}
</style>
