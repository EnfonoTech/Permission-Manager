<!-- permission_manager/public/js/pm_workflow_builder/components/FrappeControl.vue
     A real Frappe control (Link awesomplete, Select, Check, ...) bound to one field of a
     plain object. The control writes straight into `doc` (that is how a Frappe control
     without a form stores its value), then `change` tells the builder an edit happened.
     Give it a :key that changes with the object, so a new object gets a new control. -->
<script setup>
import { onBeforeUnmount, onMounted, ref, watch } from "vue";

const props = defineProps({
	df: { type: Object, required: true },
	doc: { type: Object, required: true },
	readOnly: { type: Boolean, default: false },
	onlyInput: { type: Boolean, default: false },
});
const emit = defineEmits(["change"]);
const el = ref(null);
let control = null;

const same = (a, b) => (a ?? "") === (b ?? "") || String(a ?? "") === String(b ?? "");

onMounted(() => {
	const df = Object.assign({}, props.df, {
		read_only: props.readOnly ? 1 : props.df.read_only || 0,
		reqd: 0,
		change: () => emit("change", props.doc[props.df.fieldname]),
	});
	if (df.fieldtype === "Dynamic Link" && !df.get_options) {
		df.get_options = () => props.doc[props.df.options];
	}
	control = frappe.ui.form.make_control({
		df,
		parent: el.value,
		doc: props.doc,
		render_input: true,
		only_input: props.onlyInput,
	});
	const value = props.doc[props.df.fieldname];
	if (!same(control.get_value?.(), value)) control.set_input(value ?? "");
	control.refresh?.();
});

watch(
	() => props.doc[props.df.fieldname],
	(value) => {
		if (control && !same(control.get_value?.(), value)) control.set_input(value ?? "");
	}
);

onBeforeUnmount(() => {
	control?.$wrapper?.remove();
	control = null;
});
</script>

<template>
	<div ref="el" class="pmwfb-control"></div>
</template>

<style scoped>
.pmwfb-control :deep(.frappe-control) {
	margin-bottom: var(--margin-sm);
}
.pmwfb-control :deep(.help-box) {
	font-size: var(--text-xs);
}
</style>
