// permission_manager/public/js/pm_workflow_builder/store.js
// State and actions of one builder instance. Components get it with inject("store").
//
// Every edit goes through changed(): it records an undo step (debounced, so typing in a field
// is one step), refreshes the "Not Saved" indicator and schedules the server checks against
// the unsaved graph. Structural edits (states / routes added, removed, re-pointed, renamed)
// also bump `structure`, which tells the canvas to rebuild its nodes and edges.
//
// Send-back routes (and routes out of states only a send-back reaches) are folded away on the
// canvas unless `showBack` is on, or they touch the selection or the simulated path.

import { computed, reactive } from "vue";
import {
	copyRow,
	foldInfo,
	fromServer,
	isBackRoute,
	maxOrder,
	newRow,
	newState,
	snapshot,
	toPayload,
	uid,
} from "./model.js";
import { autoLayout } from "./layout.js";

const API = "permission_manager.permission_manager.api.workflow_builder.";

export function createStore({ workflow, page }) {
	const state = reactive({
		workflow,
		loading: true,
		error: null,
		saving: false,
		modified: null,
		canWrite: false,
		isSubmittable: 0,
		docFields: [],
		header: {},
		states: [],
		routes: [],
		selection: null, // {type: "state" | "route", key}
		structure: 0,
		lint: [],
		linting: false,
		panel: "checks",
		rightOpen: false,
		showBack: false,
		sim: null,
		simHighlight: null, // {states: Set<key>, routes: Set<key>}
		dirty: false,
		canUndo: false,
		canRedo: false,
	});

	let savedSnap = "";
	let lastSnap = "";
	let undoStack = [];
	let redoStack = [];
	let commitTimer = null;
	let lintTimer = null;
	let lintSeq = 0;
	const ui = { focus: null, fit: null, fitTo: null }; // set by the canvas
	const fold = computed(() => foldInfo(state.states, state.routes));

	const beforeUnload = (e) => {
		if (state.dirty) {
			e.preventDefault();
			e.returnValue = "";
		}
	};
	window.addEventListener("beforeunload", beforeUnload);

	// ── load / save ──

	function apply(data, { keepSelection = false } = {}) {
		const previous = keepSelection ? describeSelection() : null;
		const model = fromServer(data);
		state.modified = data.modified;
		state.canWrite = !!data.can_write;
		state.isSubmittable = data.is_submittable;
		state.docFields = data.doc_fields || [];
		state.header = model.header;
		state.states = model.states;
		state.routes = model.routes;
		state.lint = data.lint || [];
		if (!model.hasLayout) autoLayout(state.states, state.routes);
		state.selection = previous ? findSelection(previous) : null;
		state.sim = null;
		state.simHighlight = null;
		savedSnap = lastSnap = snapshot(state);
		undoStack = [];
		redoStack = [];
		state.dirty = false;
		syncHistoryFlags();
		state.structure += 1;
		setupPage();
	}

	async function load({ keepSelection = false } = {}) {
		state.loading = !state.states.length;
		state.error = null;
		try {
			await new Promise((resolve) => frappe.model.with_doctype("PM Workflow", resolve));
			const r = await frappe.call({ method: API + "get_builder_data", args: { workflow } });
			apply(r.message, { keepSelection });
		} catch (e) {
			state.error = __("Could not load {0}.", [workflow]);
		} finally {
			state.loading = false;
		}
	}

	function refreshIfClean() {
		if (!state.dirty && !state.saving) load({ keepSelection: true });
	}

	// A Frappe control puts its value into the model on change (blur), and a Link only once the
	// server has checked the value. Before reading the model to save or simulate, finish the
	// field being typed in: blur it, then wait for the checks that started.
	async function settle() {
		const el = document.activeElement;
		if (el && el !== document.body && el.closest && el.closest(".pmwfb") && el.blur) el.blur();
		await new Promise((resolve) => setTimeout(resolve, 60));
		if (frappe.after_ajax) await new Promise((resolve) => frappe.after_ajax(() => resolve()));
		await new Promise((resolve) => setTimeout(resolve, 30));
		flushCommit();
	}

	async function save() {
		if (!state.canWrite || state.saving) return;
		state.saving = true;
		try {
			await settle();
			const r = await frappe.call({
				method: API + "save_builder",
				args: { workflow, payload: toPayload(state) },
				freeze: true,
				freeze_message: __("Saving workflow..."),
			});
			if (r.message) {
				apply(r.message, { keepSelection: true });
				frappe.show_alert({ message: __("Saved {0}", [workflow]), indicator: "green" });
			}
		} catch (e) {
			// the server's message has already been shown
		} finally {
			state.saving = false;
		}
	}

	function setupPage() {
		page.set_title(__("Workflow Builder: {0}", [workflow]));
		page.clear_primary_action();
		page.clear_menu();
		if (state.canWrite) page.set_primary_action(__("Save"), () => save(), "save");
		page.add_menu_item(__("Open Workflow Form"), () => frappe.set_route("Form", "PM Workflow", workflow));
		page.add_menu_item(__("Reload"), () => {
			if (state.dirty) {
				frappe.confirm(__("Discard your unsaved changes and reload?"), () => load());
			} else {
				load();
			}
		});
		page.add_menu_item(__("All Workflows"), () => frappe.set_route("pm-workflow-builder"));
		updateIndicator();
	}

	function updateIndicator() {
		if (state.dirty) {
			page.set_indicator(__("Not Saved"), "orange");
		} else if (+state.header.is_active) {
			page.set_indicator(__("Active"), "green");
		} else {
			page.set_indicator(__("Inactive"), "gray");
		}
	}

	// ── change tracking / undo ──

	function syncHistoryFlags() {
		state.canUndo = undoStack.length > 0;
		state.canRedo = redoStack.length > 0;
	}

	function commit() {
		commitTimer = null;
		const snap = snapshot(state);
		if (snap === lastSnap) return;
		undoStack.push(lastSnap);
		if (undoStack.length > 100) undoStack.shift();
		redoStack = [];
		lastSnap = snap;
		state.dirty = snap !== savedSnap;
		syncHistoryFlags();
		updateIndicator();
	}

	function flushCommit() {
		if (commitTimer) {
			clearTimeout(commitTimer);
			commit();
		}
	}

	function changed({ structural = false } = {}) {
		if (structural) state.structure += 1;
		if (commitTimer) clearTimeout(commitTimer);
		commitTimer = setTimeout(commit, structural ? 0 : 400);
		state.dirty = true;
		updateIndicator();
		scheduleLint();
	}

	function restore(snap) {
		const data = JSON.parse(snap);
		state.header = data.header;
		state.states = data.states;
		state.routes = data.routes;
		if (state.selection && !findByKey(state.selection)) state.selection = null;
		lastSnap = snap;
		state.dirty = snap !== savedSnap;
		syncHistoryFlags();
		updateIndicator();
		state.structure += 1;
		scheduleLint();
	}

	function undo() {
		flushCommit();
		if (!undoStack.length) return;
		redoStack.push(lastSnap);
		restore(undoStack.pop());
	}

	function redo() {
		flushCommit();
		if (!redoStack.length) return;
		undoStack.push(lastSnap);
		restore(redoStack.pop());
	}

	function reset() {
		if (!state.dirty) return;
		frappe.confirm(__("Discard all unsaved changes?"), () => {
			undoStack.push(lastSnap);
			restore(savedSnap);
		});
	}

	// ── checks ──

	function scheduleLint() {
		if (lintTimer) clearTimeout(lintTimer);
		lintTimer = setTimeout(lintNow, 900);
	}

	async function lintNow() {
		lintTimer = null;
		const seqNo = ++lintSeq;
		state.linting = true;
		try {
			const r = await frappe.call({
				method: API + "lint_workflow",
				args: { workflow, payload: toPayload(state) },
			});
			if (seqNo === lintSeq) state.lint = r.message || [];
		} catch (e) {
			// a failed check run keeps the last findings
		} finally {
			if (seqNo === lintSeq) state.linting = false;
		}
	}

	// ── lookups ──

	function stateByKey(key) {
		return state.states.find((s) => s._key === key);
	}
	function routeByKey(key) {
		return state.routes.find((r) => r.key === key);
	}
	function stateByName(name) {
		return state.states.find((s) => (s.state || "").trim() === name);
	}
	function routeByNames(from, action, to) {
		const a = stateByName(from);
		const b = stateByName(to);
		if (!a || !b) return null;
		return state.routes.find((r) => r.from === a._key && r.to === b._key && (r.action || "") === (action || ""));
	}
	function findByKey(sel) {
		if (!sel) return null;
		return sel.type === "state" ? stateByKey(sel.key) : routeByKey(sel.key);
	}
	function describeSelection() {
		const item = findByKey(state.selection);
		if (!item) return null;
		if (state.selection.type === "state") return { type: "state", name: item.state };
		return {
			type: "route",
			from: stateByKey(item.from)?.state,
			to: stateByKey(item.to)?.state,
			action: item.action,
		};
	}
	function findSelection(desc) {
		if (desc.type === "state") {
			const s = stateByName(desc.name);
			return s ? { type: "state", key: s._key } : null;
		}
		const r = routeByNames(desc.from, desc.action, desc.to);
		return r ? { type: "route", key: r.key } : null;
	}

	// ── selection ──

	function select(sel) {
		state.selection = sel;
	}

	function focusFinding(f) {
		let sel = null;
		if (f.route) {
			const r = routeByNames(f.route.from, f.route.action, f.route.to);
			if (r) sel = { type: "route", key: r.key };
		}
		if (!sel && f.state) {
			const s = stateByName(f.state);
			if (s) sel = { type: "state", key: s._key };
		}
		if (sel) {
			select(sel);
			ui.focus && ui.focus(sel);
		}
	}

	// ── edits ──

	function guardWrite() {
		if (!state.canWrite) {
			frappe.show_alert({ message: __("You can only view this workflow."), indicator: "orange" });
			return false;
		}
		return true;
	}

	function addState(position) {
		if (!guardWrite()) return null;
		const s = newState(state.states, { x: position?.x ?? 0, y: position?.y ?? 0 });
		state.states.push(s);
		select({ type: "state", key: s._key });
		changed({ structural: true });
		return s;
	}

	function generatedRoutesOf(stateKey) {
		return state.routes.filter(
			(r) => (r.from === stateKey || r.to === stateKey) && r.rows.some((t) => +t.is_generated)
		);
	}

	function removeState(key) {
		if (!guardWrite()) return;
		const s = stateByKey(key);
		if (!s) return;
		if (generatedRoutesOf(key).length) {
			frappe.msgprint(
				__("{0} is used by routes generated from PM Approval Group. Change the approval group instead.", [
					s.state || __("This state"),
				])
			);
			return;
		}
		const touching = state.routes.filter((r) => r.from === key || r.to === key);
		const go = () => {
			state.states = state.states.filter((x) => x._key !== key);
			state.routes = state.routes.filter((r) => r.from !== key && r.to !== key);
			if (state.selection?.key === key) state.selection = null;
			changed({ structural: true });
		};
		if (touching.length) {
			frappe.confirm(
				__("Delete {0} and the {1} route(s) into and out of it?", [s.state || __("this state"), touching.length]),
				go
			);
		} else {
			go();
		}
	}

	function setStart(key) {
		if (!guardWrite()) return;
		const i = state.states.findIndex((s) => s._key === key);
		if (i <= 0) return;
		const [s] = state.states.splice(i, 1);
		state.states.unshift(s);
		changed({ structural: true });
	}

	function addRoute(from, to) {
		if (!guardWrite()) return null;
		const route = {
			key: uid("r"),
			from,
			to,
			action: "",
			rows: [newRow(maxOrder(state.routes) + 1)],
		};
		state.routes.push(route);
		select({ type: "route", key: route.key });
		changed({ structural: true });
		return route;
	}

	function removeRoute(key) {
		if (!guardWrite()) return;
		const r = routeByKey(key);
		if (!r) return;
		if (r.rows.some((t) => +t.is_generated)) {
			frappe.msgprint(
				__("This route is generated from PM Approval Group and would come back on the next rebuild. Change the approval group instead.")
			);
			return;
		}
		frappe.confirm(__("Delete the route {0} and its {1} row(s)?", [r.action || __("(no action)"), r.rows.length]), () => {
			state.routes = state.routes.filter((x) => x.key !== key);
			if (state.selection?.key === key) state.selection = null;
			changed({ structural: true });
		});
	}

	function rewire(route, end, stateKey) {
		if (!guardWrite()) return;
		if (route.rows.some((t) => +t.is_generated)) {
			frappe.msgprint(__("A generated route cannot be re-pointed here."));
			return;
		}
		route[end] = stateKey;
		changed({ structural: true });
	}

	function addRow(route, base) {
		if (!guardWrite()) return;
		const order = maxOrder(state.routes) + 1;
		route.rows.push(base ? copyRow(base, order) : newRow(order));
		changed({ structural: true });
	}

	function removeRow(route, row) {
		if (!guardWrite()) return;
		if (+row.is_generated) {
			frappe.msgprint(__("A generated row cannot be removed here. Change the approval group instead."));
			return;
		}
		if (route.rows.length === 1) {
			removeRoute(route.key);
			return;
		}
		route.rows = route.rows.filter((t) => t._key !== row._key);
		changed({ structural: true });
	}

	function deleteSelection() {
		const sel = state.selection;
		if (!sel) return;
		if (sel.type === "state") removeState(sel.key);
		else removeRoute(sel.key);
	}

	function layout() {
		if (!guardWrite()) return;
		autoLayout(state.states, state.routes);
		changed({ structural: true });
		setTimeout(() => ui.fit && ui.fit(), 50);
	}

	function moved(positions) {
		let any = false;
		positions.forEach(({ id, x, y }) => {
			const s = stateByKey(id);
			if (s && (s.x !== x || s.y !== y)) {
				s.x = x;
				s.y = y;
				any = true;
			}
		});
		if (any) changed();
	}

	// ── simulate ──

	async function simulate(form) {
		await settle();
		const args = {
			workflow,
			docname: form.mode === "document" ? form.docname || null : null,
			values: form.mode === "document" ? null : { ...form.values, owner: form.owner || undefined },
			start_state: form.start_state || null,
			as_user: form.as_user || null,
		};
		if (form.mode === "document" && !form.docname) {
			frappe.msgprint(__("Pick a document to simulate."));
			return;
		}
		// try the unsaved graph when there is one (needs write permission on the workflow)
		if (state.dirty && state.canWrite) args.payload = toPayload(state);
		let r;
		try {
			r = await frappe.call({ method: API + "simulate", args, freeze: true, freeze_message: __("Simulating...") });
		} catch (e) {
			return;
		}
		state.sim = r.message;
		highlight(r.message);
		// bring the path into view (the open panel may hide part of the canvas)
		const keys = state.simHighlight ? [...state.simHighlight.states] : [];
		setTimeout(() => ui.fitTo && ui.fitTo(keys), 60);
	}

	function highlight(result) {
		if (!result) {
			state.simHighlight = null;
			return;
		}
		const states = new Set();
		const routes = new Set();
		result.path.forEach((step) => {
			const s = stateByName(step.state);
			if (s) states.add(s._key);
			if (step.via) {
				const r = routeByNames(step.via.from, step.via.action, step.via.to);
				if (r) routes.add(r.key);
			}
		});
		state.simHighlight = { states, routes };
	}

	function clearSim() {
		state.sim = null;
		state.simHighlight = null;
	}

	// ── what the canvas draws ──

	// A folded route is drawn when send-backs are shown, or when it touches the selection or
	// lies on the simulated path.
	function routeShown(route) {
		if (state.showBack || !fold.value.folded.has(route.key)) return true;
		const sel = state.selection;
		if (sel && sel.type === "route" && sel.key === route.key) return true;
		if (sel && sel.type === "state" && (route.from === sel.key || route.to === sel.key)) return true;
		return !!(state.simHighlight && state.simHighlight.routes.has(route.key));
	}

	function openPanel(id) {
		state.panel = id;
		state.rightOpen = true;
	}

	function dispose() {
		if (commitTimer) clearTimeout(commitTimer);
		if (lintTimer) clearTimeout(lintTimer);
		window.removeEventListener("beforeunload", beforeUnload);
	}

	return {
		state,
		ui,
		fold,
		routeShown,
		openPanel,
		load,
		refreshIfClean,
		save,
		undo,
		redo,
		reset,
		changed,
		lintNow,
		select,
		focusFinding,
		stateByKey,
		routeByKey,
		stateByName,
		addState,
		removeState,
		setStart,
		addRoute,
		removeRoute,
		rewire,
		addRow,
		removeRow,
		deleteSelection,
		layout,
		moved,
		simulate,
		clearSim,
		isBackRoute,
		dispose,
	};
}
