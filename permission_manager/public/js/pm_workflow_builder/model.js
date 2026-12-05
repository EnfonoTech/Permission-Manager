// permission_manager/public/js/pm_workflow_builder/model.js
// The builder's in-memory model of a PM Workflow and its conversion to and from the server.
//
// A *route* is every transition row sharing (state, action, next_state); the canvas draws one
// edge per route, the rows are its approvers / conditions. States and routes carry client-only
// keys (`_key`, `key`) so a state can be renamed without losing its edges; rows keep `_order`,
// their position in the stored table, because the engine reads rows in idx order.

let seq = 0;
export function uid(prefix) {
	seq += 1;
	return `${prefix}-${Date.now().toString(36)}-${seq.toString(36)}`;
}

// Same rule as workflow_builder.is_back_route: the verb anywhere ("Reject", "Finance Reject"),
// unless the action leads with a forward verb ("Approve Return").
export const BACK_ACTION_RE = /\b(reject|return|send\s*back|decline|revert)/i;
export const FORWARD_LEAD_RE = /^\s*(approve|accept|submit|confirm|verify|send\s+for)\b/i;

export function isBackRoute(route) {
	const action = route.action || "";
	return (
		(BACK_ACTION_RE.test(action) && !FORWARD_LEAD_RE.test(action)) ||
		(route.rows || []).some((r) => +r.is_return_for_correction)
	);
}

export const DOC_STATUS = [
	{ value: "0", label: "Draft" },
	{ value: "1", label: "Submitted" },
	{ value: "2", label: "Cancelled" },
];

export function statusLabel(value) {
	const hit = DOC_STATUS.find((d) => d.value === String(value ?? "0"));
	return __(hit ? hit.label : "Draft");
}

export function newState(states, extra = {}) {
	const first = states[0] || {};
	return {
		_key: uid("s"),
		name: null,
		state: "",
		doc_status: "0",
		edit_permission_type: first.edit_permission_type || "Role",
		allow_edit: first.allow_edit || "System Manager",
		send_email: 1,
		is_optional_state: 0,
		avoid_status_override: 0,
		update_field: "",
		update_value: "",
		next_action_email_template: "",
		company: "",
		message: "",
		notify_on_enter: 0,
		notify_recipients: "",
		notify_creator: 0,
		sla_reminder_days: 0,
		sla_escalate_days: 0,
		sla_escalate_to: "",
		x: 0,
		y: 0,
		...extra,
	};
}

export function newRow(order, extra = {}) {
	return {
		_key: uid("t"),
		_order: order,
		name: null,
		approver_type: "Role",
		allowed: "",
		condition: "",
		allow_self_approval: 1,
		priority: "Medium",
		require_comment: 0,
		require_attachment: 0,
		is_return_for_correction: 0,
		send_email_to_creator: 0,
		use_approver_matrix: 0,
		matrix_level: 1,
		matrix_fallback_role: "",
		company: "",
		is_generated: 0,
		...extra,
	};
}

// A copy of a row as a new, hand-written row.
export function copyRow(row, order) {
	const out = { ...row, _key: uid("t"), _order: order, name: null, is_generated: 0 };
	delete out.idx;
	return out;
}

// Same as workflow_builder.LAYOUT_VERSION. Positions saved by an older layout are laid out again.
export const LAYOUT_VERSION = 2;

export function fromServer(data) {
	const layout = data.layout || {};
	const positions = (+layout.version >= LAYOUT_VERSION && layout.positions) || {};
	const states = (data.states || []).map((r) => {
		const pos = positions[r.state];
		return { ...r, _key: uid("s"), x: pos ? pos.x : null, y: pos ? pos.y : null };
	});
	const keyOf = {};
	states.forEach((s) => {
		if (s.state && !(s.state in keyOf)) keyOf[s.state] = s._key;
	});
	// A row that names a state missing from the list (the engine would refuse it) still gets a
	// node, so it can be seen and fixed; the checks flag it.
	const keyFor = (name) => {
		if (!(name in keyOf)) {
			const ghost = newState(states, { state: name || "", _ghost: 1, x: null, y: null });
			states.push(ghost);
			keyOf[name] = ghost._key;
		}
		return keyOf[name];
	};

	const routes = [];
	const byKey = {};
	(data.transitions || []).forEach((t, i) => {
		const from = keyFor(t.state);
		const to = keyFor(t.next_state);
		const k = `${from}|${t.action || ""}|${to}`;
		let route = byKey[k];
		if (!route) {
			route = byKey[k] = { key: uid("r"), from, to, action: t.action || "", rows: [] };
			routes.push(route);
		}
		const row = { ...t, _key: uid("t"), _order: i };
		delete row.state;
		delete row.next_state;
		delete row.action;
		route.rows.push(row);
	});
	return {
		header: { ...(data.header || {}) },
		states,
		routes,
		hasLayout: states.every((s) => s.x !== null && s.y !== null),
	};
}

function strip(obj) {
	const out = {};
	Object.keys(obj).forEach((k) => {
		if (!k.startsWith("_") && k !== "x" && k !== "y") out[k] = obj[k];
	});
	return out;
}

export function toPayload(state) {
	const nameOf = {};
	state.states.forEach((s) => (nameOf[s._key] = (s.state || "").trim()));
	const rows = [];
	state.routes.forEach((r) => {
		r.rows.forEach((t) => {
			rows.push({
				...strip(t),
				_order: t._order,
				state: nameOf[r.from] || "",
				next_state: nameOf[r.to] || "",
				action: r.action || "",
			});
		});
	});
	rows.sort((a, b) => a._order - b._order);
	const positions = {};
	state.states.forEach((s) => {
		const name = (s.state || "").trim();
		if (name) positions[name] = { x: Math.round(s.x || 0), y: Math.round(s.y || 0) };
	});
	return {
		modified: state.modified,
		header: { ...state.header },
		states: state.states.map((s) => ({ ...strip(s), state: (s.state || "").trim() })),
		transitions: rows.map((r) => {
			const out = { ...r };
			delete out._order;
			return out;
		}),
		layout: { positions },
	};
}

export function snapshot(state) {
	return JSON.stringify({ header: state.header, states: state.states, routes: state.routes });
}

export function maxOrder(routes) {
	let max = -1;
	routes.forEach((r) => r.rows.forEach((t) => (max = Math.max(max, t._order))));
	return max;
}

// Who a route goes to, in a few words, for the edge label.
export function approverSummary(route) {
	const names = [];
	route.rows.forEach((t) => {
		let label;
		if (+t.use_approver_matrix) label = __("Chain L{0}", [t.matrix_level || 1]);
		else label = t.allowed || __("Nobody");
		if (!names.includes(label)) names.push(label);
	});
	if (!names.length) return __("No approver");
	return names.length === 1 ? names[0] : `${names[0]} +${names.length - 1}`;
}

// Who acts at a state: the approvers of every route out of it, in order.
export function whoActs(stateKey, routes) {
	const names = [];
	routes.forEach((r) => {
		if (r.from !== stateKey) return;
		r.rows.forEach((t) => {
			const label = +t.use_approver_matrix ? __("Chain L{0}", [t.matrix_level || 1]) : t.allowed;
			if (label && !names.includes(label)) names.push(label);
		});
	});
	return names;
}

// What the canvas folds away unless asked. `reach`: states the start state reaches by forward
// routes. `backRegion`: states only a send-back reaches (Rejected), and what they lead to.
// `folded`: route keys of every send-back route and of every route out of the back region
// (Rejected -> Send for Approval -> ...), which repeat the forward routes.
export function foldInfo(states, routes) {
	const start = states.length ? states[0]._key : null;
	const out = {};
	routes.forEach((r) => {
		if (r.from === r.to || isBackRoute(r)) return;
		(out[r.from] = out[r.from] || []).push(r.to);
	});
	const reach = new Set();
	const queue = [];
	if (start) {
		reach.add(start);
		queue.push(start);
	}
	while (queue.length) {
		const k = queue.shift();
		(out[k] || []).forEach((n) => {
			if (!reach.has(n)) {
				reach.add(n);
				queue.push(n);
			}
		});
	}
	const backRegion = new Set();
	let grew = true;
	while (grew) {
		grew = false;
		routes.forEach((r) => {
			if (r.from === r.to || reach.has(r.to) || backRegion.has(r.to)) return;
			if ((reach.has(r.from) && isBackRoute(r)) || backRegion.has(r.from)) {
				backRegion.add(r.to);
				grew = true;
			}
		});
	}
	const folded = new Set();
	routes.forEach((r) => {
		if (r.from !== r.to && (isBackRoute(r) || backRegion.has(r.from))) folded.add(r.key);
	});
	return { reach, backRegion, folded };
}

// Field names a condition reads: doc.x and doc.get("x").
export function conditionFields(condition) {
	const out = new Set();
	const text = condition || "";
	for (const m of text.matchAll(/\bdoc\.([A-Za-z_][A-Za-z0-9_]*)/g)) {
		if (!["get", "items", "keys", "values"].includes(m[1])) out.add(m[1]);
	}
	for (const m of text.matchAll(/\bdoc\.get\(\s*["']([A-Za-z0-9_]+)["']/g)) out.add(m[1]);
	return [...out];
}
