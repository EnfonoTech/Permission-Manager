// permission_manager/public/js/pm_workflow_builder.bundle.js
// Entry of the PM Workflow visual builder. Loaded on demand by the desk page
// pm-workflow-builder (frappe.require), never by app_include_js, so the desk does not carry
// Vue Flow. Vue, Vue Flow and @vue-flow/background resolve from frappe's node_modules through
// the esbuild NODE_PATHS every app's bundles are built with.

import { createApp } from "vue";
import App from "./pm_workflow_builder/App.vue";
import { createStore } from "./pm_workflow_builder/store.js";

class PMWorkflowBuilder {
	constructor({ wrapper, page, workflow }) {
		this.$wrapper = $(wrapper);
		this.page = page;
		this.workflow = workflow;
		this.store = createStore({ workflow, page });
		this.app = createApp(App);
		SetVueGlobals(this.app);
		this.app.provide("store", this.store);
		this.app.mount(this.$wrapper.get(0));
		this.store.load();
	}

	refresh() {
		this.store.refreshIfClean();
	}

	destroy() {
		this.store.dispose();
		this.app.unmount();
	}
}

frappe.provide("frappe.ui");
frappe.ui.PMWorkflowBuilder = PMWorkflowBuilder;
export default PMWorkflowBuilder;
