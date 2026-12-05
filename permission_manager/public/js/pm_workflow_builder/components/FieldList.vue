<!-- permission_manager/public/js/pm_workflow_builder/components/FieldList.vue
     Fields of a doctype (from its meta) rendered as Frappe controls over one object.
     `overrides` patches a field's definition (options, label...). depends_on is honoured for
     the forms these doctypes use ("fieldname", "eval:doc.fieldname", "eval:!doc.fieldname");
     anything else is shown. No expression is evaluated. -->
<script setup>
import { computed, inject } from "vue";
import FrappeControl from "./FrappeControl.vue";

const props = defineProps({
	doctype: { type: String, required: true },
	fields: { type: Array, required: true },
	doc: { type: Object, required: true },
	docKey: { type: String, required: true },
	readOnly: { type: Boolean, default: false },
	overrides: { type: Object, default: () => ({}) },
	structural: { type: Array, default: () => [] },
});

const store = inject("store");
const SIMPLE = /^(?:eval:)?\s*(!)?\s*(?:doc\.)?([A-Za-z_][A-Za-z0-9_]*)\s*$/;

function visible(df) {
	const cond = (df.depends_on || "").trim();
	if (!cond) return true;
	const m = cond.match(SIMPLE);
	if (!m) return true;
	const value = props.doc[m[2]];
	const truthy = !!value && value !== "0";
	return m[1] ? !truthy : truthy;
}

const dfs = computed(() =>
	props.fields
		.map((fieldname) => {
			const base = frappe.meta.get_docfield(props.doctype, fieldname);
			if (!base) return null;
			return { ...base, ...(props.overrides[fieldname] || {}) };
		})
		.filter(Boolean)
);

function onChange(df) {
	store.changed({ structural: props.structural.includes(df.fieldname) });
}
</script>

<template>
	<div class="pmwfb-fields">
		<template v-for="df in dfs" :key="docKey + ':' + df.fieldname">
			<FrappeControl
				v-if="visible(df)"
				:df="df"
				:doc="doc"
				:read-only="readOnly || !!df.read_only"
				@change="onChange(df)"
			/>
		</template>
	</div>
</template>
