// permission_manager/permission_manager/page/pm_workflow_builder/pm_workflow_builder.js
// Visual builder for PM Workflow.
//   /app/pm-workflow-builder          every PM Workflow, plus "New Workflow"
//   /app/pm-workflow-builder/<name>   that workflow on the canvas
// The canvas (Vue + Vue Flow) is pm_workflow_builder.bundle.js, loaded on first use only.
// Leaving the page and coming back keeps the open workflow and its unsaved edits.

frappe.pages["pm-workflow-builder"].on_page_load = function (wrapper) {
	frappe.ui.make_app_page({
		parent: wrapper,
		title: __("Workflow Builder"),
		single_column: true,
	});
	wrapper.pm_wfb = new PMWorkflowBuilderPage(wrapper);
};

frappe.pages["pm-workflow-builder"].on_page_show = function (wrapper) {
	wrapper.pm_wfb && wrapper.pm_wfb.show();
};

class PMWorkflowBuilderPage {
	constructor(wrapper) {
		this.wrapper = wrapper;
		this.page = wrapper.page;
		this.$main = $(wrapper).find(".layout-main-section");
		this.builder = null; // frappe.ui.PMWorkflowBuilder of the open workflow
		this.loading = null; // workflow whose bundle is still loading
		this.list_data = [];
	}

	show() {
		const route = frappe.get_route();
		if (route[0] !== "pm-workflow-builder") return;
		const workflow = route[1] ? String(route[1]) : null;
		const open = this.builder && this.builder.workflow;

		if (workflow && workflow === open) {
			this.builder.refresh();
			return;
		}
		if (open && this.builder.store.state.dirty) {
			frappe.confirm(
				__("Discard your unsaved changes to {0}?", [`<b>${frappe.utils.escape_html(open)}</b>`]),
				() => this.go(workflow, true),
				() => frappe.set_route("pm-workflow-builder", open)
			);
			return;
		}
		this.go(workflow, false);
	}

	go(workflow, discard) {
		if (discard && this.builder) this.builder.store.state.dirty = false;
		this.close_builder();
		workflow ? this.open_builder(workflow) : this.show_list();
	}

	close_builder() {
		if (this.builder) {
			this.builder.destroy();
			this.builder = null;
		}
		$(this.wrapper).removeClass("pm-wfb-page");
		this.$main.empty();
		this.page.clear_primary_action();
		this.page.clear_menu();
		this.page.clear_indicator();
	}

	open_builder(workflow) {
		this.page.set_title(__("Workflow Builder: {0}", [workflow]));
		$(this.wrapper).addClass("pm-wfb-page");
		this.$main.html(`<div class="text-muted" style="padding: 40px; text-align: center">${__("Loading...")}</div>`);
		this.loading = workflow;
		frappe.require("pm_workflow_builder.bundle.js").then(() => {
			// the user may have moved on while the bundle loaded
			if (this.loading !== workflow || frappe.get_route()[1] !== workflow) return;
			this.loading = null;
			this.$main.empty();
			const $root = $('<div class="pm-wfb-root"></div>').appendTo(this.$main);
			this.builder = new frappe.ui.PMWorkflowBuilder({
				wrapper: $root.get(0),
				page: this.page,
				workflow,
			});
		});
	}

	// ── the list ──

	show_list() {
		this.loading = null;
		this.page.set_title(__("Workflow Builder"));
		this.page.set_primary_action(__("New Workflow"), () => this.new_workflow_dialog(), "add");
		this.page.add_menu_item(__("PM Workflow List"), () => frappe.set_route("List", "PM Workflow"));
		this.$main.html(`
			<div class="pm-wfb-list" style="padding: var(--padding-md)">
				<div class="flex" style="gap: 8px; margin-bottom: 12px; align-items: center">
					<input type="search" class="form-control input-sm pm-wfb-filter" style="max-width: 320px"
						placeholder="${__("Filter by name, document type or company")}">
					<span class="text-muted small pm-wfb-count"></span>
				</div>
				<div class="pm-wfb-table text-muted">${__("Loading...")}</div>
			</div>`);
		this.$main.find(".pm-wfb-filter").on("input", frappe.utils.debounce(() => this.render_list(), 150));
		frappe
			.call("permission_manager.permission_manager.api.workflow_builder.list_workflows")
			.then((r) => {
				this.list_data = r.message || [];
				this.render_list();
			});
	}

	render_list() {
		const esc = frappe.utils.escape_html;
		const q = (this.$main.find(".pm-wfb-filter").val() || "").trim().toLowerCase();
		const rows = this.list_data.filter(
			(w) =>
				!q ||
				[w.name, w.document_type, w.company].some((v) => (v || "").toLowerCase().includes(q))
		);
		this.$main.find(".pm-wfb-count").text(__("{0} of {1}", [rows.length, this.list_data.length]));
		if (!this.list_data.length) {
			this.$main.find(".pm-wfb-table").html(`<p>${__("No PM Workflow yet. Start one with New Workflow.")}</p>`);
			return;
		}
		const body = rows
			.map(
				(w) => `
				<tr>
					<td><a href="/app/pm-workflow-builder/${encodeURIComponent(w.name)}" class="bold">${esc(w.name)}</a></td>
					<td>${esc(w.document_type || "")}</td>
					<td>${esc(w.company || "")}</td>
					<td class="text-right">${cint(w.states)}</td>
					<td class="text-right">${cint(w.rows)}</td>
					<td>${
						cint(w.is_active)
							? `<span class="indicator-pill green">${__("Active")}</span>`
							: `<span class="indicator-pill gray">${__("Inactive")}</span>`
					}</td>
					<td class="text-muted">${w.modified ? comment_when(w.modified) : ""}</td>
				</tr>`
			)
			.join("");
		this.$main.find(".pm-wfb-table").removeClass("text-muted").html(`
			<table class="table table-hover" style="margin: 0">
				<thead><tr>
					<th>${__("Workflow")}</th><th>${__("Document Type")}</th><th>${__("Company")}</th>
					<th class="text-right">${__("States")}</th><th class="text-right">${__("Rows")}</th>
					<th>${__("Status")}</th><th>${__("Modified")}</th>
				</tr></thead>
				<tbody>${body}</tbody>
			</table>`);
	}

	new_workflow_dialog() {
		const d = new frappe.ui.Dialog({
			title: __("New PM Workflow"),
			fields: [
				{ fieldname: "workflow_name", label: __("Workflow Name"), fieldtype: "Data", reqd: 1 },
				{
					fieldname: "document_type",
					label: __("Document Type"),
					fieldtype: "Link",
					options: "DocType",
					reqd: 1,
					get_query: () => ({ filters: { istable: 0, issingle: 0 } }),
				},
				{
					fieldname: "note",
					fieldtype: "HTML",
					options: `<p class="text-muted small">${__(
						"It starts inactive, with a Draft state and one Approve route, so nothing routes through it until you switch it on."
					)}</p>`,
				},
			],
			primary_action_label: __("Create"),
			primary_action: (values) => {
				d.get_primary_btn().prop("disabled", true);
				frappe
					.call({
						method: "permission_manager.permission_manager.api.workflow_builder.create_workflow",
						args: values,
					})
					.then((r) => {
						d.hide();
						if (r.message) frappe.set_route("pm-workflow-builder", r.message);
					})
					.finally(() => d.get_primary_btn().prop("disabled", false));
			},
		});
		d.show();
	}
}
