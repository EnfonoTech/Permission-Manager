# Copyright (c) 2026, siva <siva@enfono.com>
# License: MIT
"""Server side of the PM Workflow visual builder (page `pm-workflow-builder`).

The builder draws a PM Workflow as a graph: one node per state and one edge per *route*, a
route being every transition row that shares (state, action, next_state). A workflow of six
states carries 36-78 rows on Steel Force because each route is repeated per role and per
condition, so drawing one node per row, as Frappe's own Workflow builder does, is unreadable.
Rows stay the unit of storage; grouping is only how they are drawn.

Endpoints
    list_workflows     the landing list
    get_builder_data   the workflow, its rows, the saved layout and the fields of its doctype
    save_builder       writes the edited graph back, guarding generated rows and stale edits
    lint_workflow      structural checks on a saved or an unsaved graph
    simulate           walks a document (a real one or sample values) through the graph
    create_workflow    a new, inactive workflow to start drawing on

Nothing here writes outside the PM Workflow being saved, and `simulate` writes nothing.
Conditions are only ever run through frappe.safe_eval with the engine's own globals
(workflow.get_workflow_safe_globals), exactly as the engine runs them; lint only parses them.
"""

import ast
import json
import re

import frappe
from frappe import _
from frappe.utils import cint, cstr

# Field types that hold no value of their own.
LAYOUT_TYPES = frozenset(
	(
		"Section Break",
		"Column Break",
		"Tab Break",
		"HTML",
		"Button",
		"Fold",
		"Heading",
		"Table",
		"Table MultiSelect",
	)
)

# Field types a condition cannot sensibly compare.
CONDITION_SKIP_TYPES = LAYOUT_TYPES | frozenset(
	(
		"Attach",
		"Attach Image",
		"Image",
		"Signature",
		"Text Editor",
		"HTML Editor",
		"Markdown Editor",
		"Code",
		"Barcode",
		"Geolocation",
		"Password",
		"JSON",
	)
)

# PM Workflow fields the builder never changes: identity, storage and the child tables
# it rewrites itself.
HEADER_FIXED = frozenset(
	("workflow_name", "document_type", "workflow_state_field", "states", "transitions", "workflow_data")
)

STANDARD_DOC_FIELDS = (
	("name", "ID", "Data", None),
	("owner", "Created By", "Link", "User"),
	("docstatus", "Document Status", "Int", None),
	("creation", "Created On", "Datetime", None),
	("modified", "Last Updated On", "Datetime", None),
)

# An action whose name starts like this sends the document back rather than forward.
# An action that sends a document back: the verb anywhere ("Reject", "Finance Reject",
# "Return for Correction"), unless the action leads with a forward verb ("Approve Return").
BACK_ACTION_RE = re.compile(r"\b(reject|return|send\s*back|decline|revert)", re.IGNORECASE)
FORWARD_LEAD_RE = re.compile(r"^\s*(approve|accept|submit|confirm|verify|send\s+for)\b", re.IGNORECASE)
DOC_ATTR_RE = re.compile(r"\bdoc\.([A-Za-z_][A-Za-z0-9_]*)")
DOC_GET_RE = re.compile(r"\bdoc\.get\(\s*[\"']([A-Za-z0-9_]+)[\"']")
DOC_METHODS = frozenset(("get", "items", "keys", "values"))


# ─── Helpers ─────────────────────────────────────────────────────────────────


def _child_fields(doctype: str) -> list[str]:
	return [df.fieldname for df in frappe.get_meta(doctype).fields if df.fieldtype not in LAYOUT_TYPES]


def _header_fields() -> list[str]:
	return [
		df.fieldname
		for df in frappe.get_meta("PM Workflow").fields
		if df.fieldtype not in LAYOUT_TYPES and df.fieldname not in HEADER_FIXED
	]


def _header_of(doc) -> dict:
	return {f: doc.get(f) for f in ("workflow_name", "document_type", "workflow_state_field", *_header_fields())}


def _row_dict(row, fields) -> dict:
	out = {f: row.get(f) for f in fields}
	out["name"] = row.get("name")
	out["idx"] = row.get("idx")
	return out


def _rows_of(doc) -> tuple[list, list]:
	states = [_row_dict(r, _child_fields("PM Workflow Document State")) for r in doc.states]
	transitions = [_row_dict(r, _child_fields("PM Workflow Transition")) for r in doc.transitions]
	return states, transitions


# Version of the stored layout. 2: the layered left-to-right layout. The builder lays out again
# the positions an older version saved, rather than show them.
LAYOUT_VERSION = 2


def _parse_layout(raw) -> dict:
	"""The builder's own layout, or an empty one.

	`workflow_data` was copied from Frappe's Workflow, whose builder stores a list of Vue Flow
	elements there. Anything that is not this builder's dict is ignored rather than trusted.
	"""
	if not raw:
		return {}
	try:
		data = json.loads(raw) if isinstance(raw, str) else raw
	except (TypeError, ValueError):
		return {}
	if not isinstance(data, dict) or data.get("builder") != "pm":
		return {}
	positions = data.get("positions") or {}
	return {
		"builder": "pm",
		"version": cint(data.get("version")) or 1,
		"positions": {
			cstr(k): {"x": float(v.get("x") or 0), "y": float(v.get("y") or 0)}
			for k, v in positions.items()
			if isinstance(v, dict)
		},
	}


def _clean_layout(layout, state_names) -> str:
	positions = {}
	for name, pos in ((layout or {}).get("positions") or {}).items():
		if name in state_names and isinstance(pos, dict):
			positions[name] = {
				"x": round(float(pos.get("x") or 0), 1),
				"y": round(float(pos.get("y") or 0), 1),
			}
	return json.dumps({"builder": "pm", "version": LAYOUT_VERSION, "positions": positions}, sort_keys=True)


def is_back_route(row) -> bool:
	"""A route that sends a document back (reject / return for correction)."""
	if cint(row.get("is_return_for_correction")):
		return True
	action = cstr(row.get("action"))
	return bool(BACK_ACTION_RE.search(action)) and not FORWARD_LEAD_RE.match(action)


def get_doc_fields(document_type: str) -> list[dict]:
	"""Fields of the routed doctype that a condition can compare, for the condition builder."""
	meta = frappe.get_meta(document_type)
	out = []
	for df in meta.fields:
		if df.fieldtype in CONDITION_SKIP_TYPES or not df.fieldname:
			continue
		out.append(
			{
				"fieldname": df.fieldname,
				"label": _(df.label) if df.label else df.fieldname,
				"fieldtype": df.fieldtype,
				"options": df.options if df.fieldtype in ("Select", "Link", "Dynamic Link") else None,
			}
		)
	for fieldname, label, fieldtype, options in STANDARD_DOC_FIELDS:
		out.append({"fieldname": fieldname, "label": _(label), "fieldtype": fieldtype, "options": options})
	return out


def _initial_state(states) -> str:
	"""The state a new document starts in.

	process_workflow_actions stamps `states[0]` on a document that has none, so the first row
	is the start state; the builder keeps that order.
	"""
	for s in states:
		if cstr(s.get("state")).strip():
			return cstr(s.get("state")).strip()
	return ""


# ─── Read ────────────────────────────────────────────────────────────────────


@frappe.whitelist()
def list_workflows() -> list[dict]:
	frappe.has_permission("PM Workflow", "read", throw=True)
	workflows = frappe.get_list(
		"PM Workflow",
		fields=["name", "document_type", "is_active", "company", "modified"],
		order_by="is_active desc, document_type asc, name asc",
		limit_page_length=0,
	)
	if not workflows:
		return []
	names = [w.name for w in workflows]
	counts = {}
	for child, key in (("PM Workflow Document State", "states"), ("PM Workflow Transition", "rows")):
		for r in frappe.get_all(
			child,
			filters={"parent": ["in", names], "parenttype": "PM Workflow"},
			fields=["parent", "count(*) as n"],
			group_by="parent",
		):
			counts.setdefault(r.parent, {})[key] = r.n
	for w in workflows:
		w.states = counts.get(w.name, {}).get("states", 0)
		w.rows = counts.get(w.name, {}).get("rows", 0)
	return workflows


@frappe.whitelist()
def get_builder_data(workflow: str) -> dict:
	doc = frappe.get_doc("PM Workflow", workflow)
	doc.check_permission("read")
	return _builder_payload(doc)


def _builder_payload(doc) -> dict:
	header = _header_of(doc)
	states, transitions = _rows_of(doc)
	meta = frappe.get_meta(doc.document_type)
	return {
		"name": doc.name,
		"modified": cstr(doc.modified),
		"can_write": bool(frappe.has_permission("PM Workflow", "write", doc=doc)),
		"is_submittable": cint(meta.is_submittable),
		"header": header,
		"states": states,
		"transitions": transitions,
		"layout": _parse_layout(doc.workflow_data),
		"doc_fields": get_doc_fields(doc.document_type),
		"lint": _lint(doc.document_type, header, states, transitions),
	}


# ─── Save ────────────────────────────────────────────────────────────────────


@frappe.whitelist(methods=["POST"])
def save_builder(workflow: str, payload) -> dict:
	"""Write the edited graph back to the PM Workflow.

	payload = {modified, header, states, transitions, layout, stamp_blank_states}; rows in the
	order they are to be stored. Guards, beyond what PM Workflow.validate already does:
	  - a stale `modified` is refused, so two editors cannot overwrite each other;
	  - rows generated from PM Approval Group (`is_generated`) are taken from the database as
	    they are: the next rebuild regenerates them, so an edit made here would not last;
	  - a row name is only reused when it belongs to this workflow, so a crafted payload cannot
	    move another workflow's row into this one;
	  - any lint error stops the save before anything is written;
	  - the back-fill of documents with a blank state (PM Workflow.on_update) is skipped unless
	    asked for: process_workflow_actions stamps such a document the next time it is saved.
	"""
	payload = frappe.parse_json(payload) or {}
	doc = frappe.get_doc("PM Workflow", workflow)
	doc.check_permission("write")

	if cstr(payload.get("modified")) != cstr(doc.modified):
		frappe.throw(
			_("{0} was changed after you opened it (last saved by {1}). Reload the builder and redo your changes.").format(
				frappe.bold(doc.name), frappe.bold(doc.modified_by)
			),
			title=_("Workflow Changed"),
		)

	_apply_header(doc, payload.get("header") or {})
	_apply_states(doc, payload.get("states") or [])
	_apply_transitions(doc, payload.get("transitions") or [])

	states, transitions = _rows_of(doc)
	errors = [f for f in _lint(doc.document_type, _header_of(doc), states, transitions) if f["severity"] == "error"]
	if errors:
		frappe.throw(
			"<br>".join(frappe.utils.escape_html(e["message"]) for e in errors[:15]),
			title=_("Fix these before saving"),
		)

	state_names = {cstr(s.state) for s in doc.states}
	doc.workflow_data = _clean_layout(payload.get("layout"), state_names)
	doc.flags.skip_default_state_stamp = not cint(payload.get("stamp_blank_states"))
	doc.save()
	return _builder_payload(doc)


def _apply_header(doc, header_in: dict):
	for f in _header_fields():
		if f in header_in:
			doc.set(f, header_in.get(f))


def _merged_row(existing, incoming: dict, fields: list[str]) -> dict:
	"""Start from the stored row, so a field the client did not send keeps its value."""
	row = {f: existing.get(f) for f in fields} if existing else {}
	for f in fields:
		if f in incoming:
			row[f] = incoming.get(f)
	return row


def _apply_states(doc, states_in: list):
	fields = _child_fields("PM Workflow Document State")
	existing = {r.name: r for r in doc.states}
	rows = []
	for i, s in enumerate(states_in, 1):
		name = s.get("name")
		row = _merged_row(existing.get(name), s, fields)
		if name in existing:
			row["name"] = name
		row["idx"] = i
		rows.append(row)
	doc.set("states", rows)


def _apply_transitions(doc, transitions_in: list):
	fields = _child_fields("PM Workflow Transition")
	existing = {r.name: r for r in doc.transitions}
	generated = {r.name for r in doc.transitions if cint(r.is_generated)}
	seen_generated = set()
	rows = []
	for t in transitions_in:
		name = t.get("name")
		if name in generated:
			seen_generated.add(name)
			row = {f: existing[name].get(f) for f in fields}
			row["name"] = name
		else:
			row = _merged_row(existing.get(name), t, fields)
			if name in existing:
				row["name"] = name
			# only approval_group._build stamps a row as generated
			row["is_generated"] = 0
		row["idx"] = len(rows) + 1
		rows.append(row)

	missing = [existing[n] for n in existing if n in generated and n not in seen_generated]
	if missing:
		frappe.throw(
			_(
				"These routes are generated from PM Approval Group and come back on the next rebuild, "
				"so they cannot be removed here: {0}. Change the approval group instead."
			).format(", ".join(f"{r.state} → {r.action} → {r.next_state}" for r in missing[:5])),
			title=_("Generated Routes"),
		)
	doc.set("transitions", rows)


# ─── Create ──────────────────────────────────────────────────────────────────


def _ensure_master(doctype: str, fieldname: str, value: str):
	if not frappe.db.exists(doctype, value):
		frappe.get_doc({"doctype": doctype, fieldname: value}).insert(ignore_permissions=True)


@frappe.whitelist(methods=["POST"])
def create_workflow(workflow_name: str, document_type: str) -> str:
	"""A new, inactive PM Workflow with a two-state skeleton to draw on.

	Inactive so that nothing routes through it until somebody switches it on.
	"""
	frappe.has_permission("PM Workflow", "create", throw=True)
	workflow_name = cstr(workflow_name).strip()
	if not workflow_name:
		frappe.throw(_("Give the workflow a name."))
	if frappe.db.exists("PM Workflow", workflow_name):
		frappe.throw(_("A PM Workflow named {0} already exists.").format(frappe.bold(workflow_name)))
	if not frappe.db.exists("DocType", document_type):
		frappe.throw(_("DocType {0} does not exist.").format(document_type))
	meta = frappe.get_meta(document_type)
	if meta.istable or meta.issingle:
		frappe.throw(_("{0} cannot have a workflow.").format(document_type))

	_ensure_master("Workflow State", "workflow_state_name", "Draft")
	_ensure_master("Workflow State", "workflow_state_name", "Approved")
	_ensure_master("Workflow Action Master", "workflow_action_name", "Approve")

	editor = {"edit_permission_type": "Role", "allow_edit": "System Manager"}
	doc = frappe.get_doc(
		{
			"doctype": "PM Workflow",
			"workflow_name": workflow_name,
			"document_type": document_type,
			"is_active": 0,
			"workflow_state_field": "workflow_state",
			"states": [
				{"state": "Draft", "doc_status": "0", **editor},
				{"state": "Approved", "doc_status": "1" if cint(meta.is_submittable) else "0", **editor},
			],
			"transitions": [
				{
					"state": "Draft",
					"action": "Approve",
					"next_state": "Approved",
					"approver_type": "Role",
					"allowed": "System Manager",
					"allow_self_approval": 1,
				}
			],
		}
	)
	doc.flags.skip_default_state_stamp = True
	doc.insert()
	return doc.name


# ─── Lint ────────────────────────────────────────────────────────────────────


@frappe.whitelist()
def lint_workflow(workflow: str, payload=None) -> list[dict]:
	"""Checks on the saved workflow, or on the unsaved graph in `payload`. Parses conditions,
	never runs them."""
	doc = frappe.get_doc("PM Workflow", workflow)
	doc.check_permission("read")
	payload = frappe.parse_json(payload) if payload else None
	header = _header_of(doc)
	if payload:
		header.update(
			{f: v for f, v in (payload.get("header") or {}).items() if f in header and f not in HEADER_FIXED}
		)
		return _lint(doc.document_type, header, payload.get("states") or [], payload.get("transitions") or [])
	states, transitions = _rows_of(doc)
	return _lint(doc.document_type, header, states, transitions)


def _condition_fields(condition: str) -> set:
	names = set(DOC_ATTR_RE.findall(condition)) | set(DOC_GET_RE.findall(condition))
	return names - DOC_METHODS


def _route_roles(rows) -> set:
	return {
		t.get("allowed")
		for t in rows
		if t.get("approver_type") == "Role" and t.get("allowed") and not cint(t.get("use_approver_matrix"))
	}


def _lint(document_type: str, header: dict, states: list, transitions: list) -> list[dict]:
	"""Findings as {severity: error|warning|info, code, message, state?, route?, row?}.

	Errors are what PM Workflow.validate or the engine would refuse; warnings are graphs that
	save but strand or mis-route documents; infos are worth knowing.
	"""
	out = []

	def add(severity, code, message, **ref):
		out.append({"severity": severity, "code": code, "message": message, **ref})

	meta = frappe.get_meta(document_type) if document_type else None
	valid_fields = set(frappe.model.default_fields) | {"doctype"}
	if meta:
		valid_fields |= {df.fieldname for df in meta.fields if df.fieldname}

	# ── states ──
	status = {}
	if not states:
		add("error", "no_states", _("The workflow has no states."))
	for i, s in enumerate(states, 1):
		name = cstr(s.get("state")).strip()
		if not name:
			add("error", "state_blank", _("State row {0} has no state.").format(i))
			continue
		if name in status:
			add("error", "state_duplicate", _("State {0} is listed twice.").format(name), state=name)
			continue
		status[name] = cstr(s.get("doc_status") or "0")
		if not s.get("edit_permission_type") or not s.get("allow_edit"):
			add(
				"error",
				"state_no_editor",
				_("State {0}: set who may edit a document in it (Edit Permission Type and Allow Edit).").format(name),
				state=name,
			)
		if s.get("update_field") and meta and not meta.has_field(s.get("update_field")):
			add(
				"warning",
				"state_update_field",
				_("State {0} sets field {1}, which {2} does not have.").format(name, s.get("update_field"), document_type),
				state=name,
			)

	initial = _initial_state(states)
	if initial and meta and cint(meta.is_submittable) and status.get(initial) != "0":
		add(
			"warning",
			"initial_not_draft",
			_("The start state {0} is not a Draft state, so a new document cannot start in it.").format(initial),
			state=initial,
		)

	if not transitions:
		add("error", "no_transitions", _("The workflow has no transitions."))

	# ── rows ──
	roles_seen, users_seen = set(), set()
	for i, t in enumerate(transitions, 1):
		a, b, act = cstr(t.get("state")), cstr(t.get("next_state")), cstr(t.get("action"))
		ref = {"route": {"from": a, "to": b, "action": act}, "row": i}
		label = f"{a or '?'} → {act or '?'} → {b or '?'}"
		if not act:
			add("error", "row_no_action", _("Row {0} ({1}) has no action.").format(i, label), **ref)
		for st in (a, b):
			if not st:
				add("error", "row_no_state", _("Row {0} ({1}) is missing a state.").format(i, label), **ref)
			elif st not in status:
				add(
					"error",
					"unknown_state",
					_("Row {0} ({1}) uses {2}, which is not in the state list.").format(i, label, st),
					**ref,
				)
		if a in status and b in status:
			x, y = status[a], status[b]
			if x == "2":
				add("error", "from_cancelled", _("{0}: a cancelled document cannot change state.").format(label), **ref)
			elif x == "1" and y == "0":
				add(
					"error",
					"submitted_to_draft",
					_("{0}: a submitted document cannot go back to a Draft state.").format(label),
					**ref,
				)
			elif x == "0" and y == "2":
				add(
					"error",
					"draft_to_cancelled",
					_("{0}: a document cannot be cancelled before it is submitted.").format(label),
					**ref,
				)

		cond = cstr(t.get("condition")).strip()
		if cond:
			try:
				ast.parse(cond, mode="eval")
			except SyntaxError as e:
				add(
					"error",
					"condition_syntax",
					_("{0}: the condition is not a valid expression ({1}).").format(label, e.msg),
					**ref,
				)
			else:
				unknown = sorted(f for f in _condition_fields(cond) if f not in valid_fields)
				if unknown:
					add(
						"warning",
						"condition_unknown_field",
						_("{0}: the condition reads {1}, which {2} does not have.").format(
							label, ", ".join(unknown), document_type
						),
						**ref,
					)

		if cint(t.get("use_approver_matrix")):
			if not t.get("matrix_fallback_role"):
				add(
					"warning",
					"matrix_no_fallback",
					_("{0}: approver matrix with no fallback role; a submitter with no chain entry cannot be routed.").format(
						label
					),
					**ref,
				)
		elif not t.get("allowed"):
			add("warning", "no_approver", _("{0}: nobody is allowed to do this.").format(label), **ref)
		elif t.get("approver_type") == "Role":
			roles_seen.add(t.get("allowed"))
		elif t.get("approver_type") == "User":
			users_seen.add(t.get("allowed"))

	if roles_seen:
		found = {
			r.name: r
			for r in frappe.get_all("Role", filters={"name": ["in", list(roles_seen)]}, fields=["name", "disabled"])
		}
		for role in sorted(roles_seen):
			if role not in found:
				add("warning", "role_missing", _("Role {0} does not exist.").format(role))
			elif cint(found[role].disabled):
				add("warning", "role_disabled", _("Role {0} is disabled.").format(role))
	if users_seen:
		enabled = set(frappe.get_all("User", filters={"name": ["in", list(users_seen)], "enabled": 1}, pluck="name"))
		for user in sorted(users_seen - enabled):
			add("warning", "user_disabled", _("User {0} is disabled or does not exist.").format(user))

	# ── graph ──
	routes = {}
	for t in transitions:
		a, b = cstr(t.get("state")), cstr(t.get("next_state"))
		if a in status and b in status:
			r = routes.setdefault((a, cstr(t.get("action")), b), {"rows": [], "back": False})
			r["rows"].append(t)
			r["back"] = r["back"] or is_back_route(t)

	out_edges = {}
	for a, _act, b in routes:
		out_edges.setdefault(a, set()).add(b)

	reachable = set()
	if initial in status:
		stack = [initial]
		while stack:
			s = stack.pop()
			if s in reachable:
				continue
			reachable.add(s)
			stack.extend(out_edges.get(s, ()))
	for name in status:
		if name != initial and name not in reachable:
			add(
				"warning",
				"unreachable",
				_("No route leads to {0} from the start state {1}.").format(name, initial),
				state=name,
			)

	for name, st in status.items():
		if st == "0" and name in reachable and not (out_edges.get(name, set()) - {name}):
			add(
				"warning",
				"dead_end",
				_("A document that reaches {0} cannot move on: it is a Draft state with no route out.").format(name),
				state=name,
			)

	finals = {n for n, st in status.items() if st == "1"}
	if finals and initial in status and not (finals & reachable):
		add("warning", "final_unreachable", _("No path leads from {0} to a submitted state.").format(initial))

	def roles_from(state):
		roles = set()
		for (x, _act, _b), r in routes.items():
			if x == state:
				roles |= _route_roles(r["rows"])
		return roles

	# A role that can send a document from the start state must be able to act on it again
	# once it is sent back, or every document it raised is stranded on the first rejection.
	entry_roles = roles_from(initial) if initial else set()
	back_targets = {b for (a, _act, b), r in routes.items() if r["back"] and b != initial and status.get(b) == "0"}
	for target in sorted(back_targets):
		gap = sorted(entry_roles - roles_from(target))
		if gap and out_edges.get(target):
			add(
				"warning",
				"stranded_after_reject",
				_(
					"{0} can send a document from {1} but has no route out of {2}: such a document is stranded once it is sent back."
				).format(", ".join(gap), initial, target),
				state=target,
			)

	# Segregation of duties: the same role clearing two approval steps back to back.
	sod_seen = set()
	for (a, _act1, b), r1 in routes.items():
		if r1["back"] or a == initial or a == b:
			continue
		roles1 = _route_roles(r1["rows"])
		for (b2, act2, c), r2 in routes.items():
			if b2 != b or r2["back"] or c == b:
				continue
			for role in sorted(roles1 & _route_roles(r2["rows"])):
				key = (role, a, b, c)
				if key in sod_seen:
					continue
				sod_seen.add(key)
				add(
					"warning",
					"same_role_twice",
					_("{0} approves {1} → {2} and then {2} → {3}: one person can clear both steps.").format(role, a, b, c),
					route={"from": b, "to": c, "action": act2},
				)

	for (a, act, b), r in routes.items():
		if r["back"] or a == initial or a == b:
			continue
		if any(cint(t.get("allow_self_approval")) for t in r["rows"]):
			add(
				"info",
				"self_approval",
				_("{0} → {1} → {2}: the creator may approve their own document.").format(a, act, b),
				route={"from": a, "to": b, "action": act},
			)

	has_sla = cint(header.get("reminder_after_days")) or cint(header.get("escalate_after_days"))
	has_sla = has_sla or any(cint(s.get("sla_reminder_days")) or cint(s.get("sla_escalate_days")) for s in states)
	if not has_sla:
		add("info", "no_sla", _("No reminder or escalation is set: overdue approvals are never chased."))

	generated = sum(1 for t in transitions if cint(t.get("is_generated")))
	if generated:
		add(
			"info",
			"generated_rows",
			_("{0} of {1} rows are generated from PM Approval Group and are locked here.").format(
				generated, len(transitions)
			),
		)
	return out


# ─── Simulate ────────────────────────────────────────────────────────────────


@frappe.whitelist()
def simulate(
	workflow: str,
	docname: str | None = None,
	values=None,
	start_state: str | None = None,
	as_user: str | None = None,
	payload=None,
) -> dict:
	"""Walk a document through the workflow without writing anything.

	The document is a real one (`docname`, read permission required) or a new one built from
	sample `values`. `payload` is the unsaved graph, so a change can be tried before it is
	saved; since that carries conditions of the caller's own, it needs write permission on the
	workflow, the same permission that authoring a condition needs.

	For every route the result gives each row's condition verdict (True / False / "session"
	for a condition that depends on who acts / "error") and who would receive the approval,
	resolved the way process_workflow_actions resolves it: approver matrix, then the warehouse
	pin for Role rows, then the role's holders. `as_user` also answers "could this user press
	it": the role / user / matrix test of get_allowed_transitions_for_user plus the
	self-approval rule.
	"""
	from permission_manager.permission_manager.workflow import get_workflow_safe_globals

	wf = frappe.get_doc("PM Workflow", workflow)
	payload = frappe.parse_json(payload) if payload else None
	wf.check_permission("write" if payload else "read")

	if payload:
		states = payload.get("states") or []
		transitions = payload.get("transitions") or []
	else:
		states, transitions = _rows_of(wf)
	states = [s for s in states if cstr(s.get("state")).strip()]
	status = {cstr(s.get("state")): cstr(s.get("doc_status") or "0") for s in states}
	state_field = wf.workflow_state_field or "workflow_state"

	if docname:
		frappe.has_permission(wf.document_type, "read", doc=docname, throw=True)
		doc = frappe.get_doc(wf.document_type, docname)
		submitter = _original_submitter(doc)
	else:
		doc = frappe.new_doc(wf.document_type)
		meta = frappe.get_meta(wf.document_type)
		for key, value in (frappe.parse_json(values) or {}).items():
			if key == "owner" or meta.has_field(key):
				doc.set(key, value)
		doc.owner = doc.owner or frappe.session.user
		submitter = doc.owner

	initial = _initial_state(states)
	start = cstr(start_state) or cstr(doc.get(state_field)) or initial
	if start not in status:
		start = initial

	resolver = _ApproverResolver(wf, doc, submitter, as_user)
	safe_globals = get_workflow_safe_globals()

	def verdict(condition):
		condition = cstr(condition).strip()
		if not condition:
			return True, None
		if "frappe.session" in condition:
			return "session", None
		try:
			return bool(frappe.safe_eval(condition, safe_globals, dict(doc=doc.as_dict()))), None
		except Exception as e:
			return "error", cstr(e)[:300]

	grouped, index = [], {}
	for t in transitions:
		a, act, b = cstr(t.get("state")), cstr(t.get("action")), cstr(t.get("next_state"))
		if a not in status or b not in status:
			continue
		key = (a, act, b)
		if key not in index:
			index[key] = {"from": a, "action": act, "to": b, "back": False, "rows": []}
			grouped.append(index[key])
		index[key]["back"] = index[key]["back"] or is_back_route(t)
		index[key]["rows"].append(t)

	routes_out = []
	for r in grouped:
		doc.set(state_field, r["from"])
		rows = []
		for t in r["rows"]:
			result, error = verdict(t.get("condition"))
			rows.append(
				{
					"name": t.get("name"),
					"condition": cstr(t.get("condition")),
					"result": result,
					"error": error,
					"approver": resolver.who(t),
					"can_act": resolver.can_act(t),
				}
			)
		open_rows = [row for row in rows if row["result"] in (True, "session")]
		routes_out.append(
			{
				"from": r["from"],
				"action": r["action"],
				"to": r["to"],
				"back": r["back"],
				"live": bool(open_rows),
				"can_act": any(row["can_act"] for row in open_rows) if as_user else None,
				"rows": rows,
			}
		)
	doc.set(state_field, start)

	return {
		"start": start,
		"initial": initial,
		"document": doc.name if docname else None,
		"owner": doc.owner,
		"submitter": submitter,
		"as_user": as_user,
		"routes": routes_out,
		"path": _happy_path(routes_out, status, start),
	}


class _ApproverResolver:
	"""Who receives an approval, and whether `as_user` may act on it. Reads only."""

	def __init__(self, wf, doc, submitter, as_user):
		self.wf, self.doc, self.submitter, self.as_user = wf, doc, submitter, as_user
		self.user_roles = set(frappe.get_roles(as_user)) if as_user else set()
		self._holders = {}
		self._matrix = {}

	def holders(self, role):
		if role not in self._holders:
			users = frappe.get_all("Has Role", filters={"role": role, "parenttype": "User"}, pluck="parent", distinct=True)
			people = []
			if users:
				people = frappe.get_all(
					"User",
					filters={"name": ["in", users], "enabled": 1},
					fields=["name", "full_name"],
					order_by="full_name asc",
				)
				people = [p for p in people if p.name not in ("Administrator", "Guest")]
			self._holders[role] = people
		return self._holders[role]

	def matrix(self, level):
		from permission_manager.permission_manager.workflow import resolve_approver

		if level not in self._matrix:
			self._matrix[level] = (
				resolve_approver(self.submitter, level, doctype=self.wf.document_type, workflow_name=self.wf.name)
				if self.submitter
				else None
			)
		return self._matrix[level]

	def who(self, t) -> dict:
		if cint(t.get("use_approver_matrix")):
			level = cint(t.get("matrix_level")) or 1
			resolved = self.matrix(level)
			if resolved:
				return {"kind": "matrix", "label": _("Approval chain, level {0}").format(level), "users": [_user_info(resolved)]}
			fallback = t.get("matrix_fallback_role")
			people = self.holders(fallback) if fallback else []
			return {
				"kind": "matrix_fallback",
				"label": _("No chain entry: fallback role {0}").format(fallback)
				if fallback
				else _("No chain entry and no fallback role"),
				"role": fallback,
				"users": people[:8],
				"count": len(people),
			}
		if t.get("approver_type") == "Role":
			role = t.get("allowed")
			warehouse = self.doc.get("to_warehouse")
			if role and warehouse:
				from permission_manager.permission_manager.doctype.pm_workflow_action.pm_workflow_action import (
					_resolve_warehouse_approver,
				)

				pinned = _resolve_warehouse_approver(role, warehouse)
				if pinned:
					return {
						"kind": "warehouse",
						"label": _("{0} for warehouse {1}").format(role, warehouse),
						"role": role,
						"users": [_user_info(pinned)],
					}
			people = self.holders(role) if role else []
			return {"kind": "role", "label": role or _("Nobody"), "role": role, "users": people[:8], "count": len(people)}
		if t.get("approver_type") == "User":
			user = t.get("allowed")
			return {"kind": "user", "label": user, "users": [_user_info(user)] if user else []}
		return {"kind": "other", "label": f"{t.get('approver_type') or ''}: {t.get('allowed') or ''}", "users": []}

	def can_act(self, t):
		user = self.as_user
		if not user:
			return None
		if user == "Administrator":
			return True
		if not cint(t.get("allow_self_approval")) and user == self.doc.owner:
			return False
		if cint(t.get("use_approver_matrix")):
			resolved = self.matrix(cint(t.get("matrix_level")) or 1)
			if resolved:
				return resolved == user
			return bool(t.get("matrix_fallback_role") and t.get("matrix_fallback_role") in self.user_roles)
		if t.get("approver_type") == "Role":
			return t.get("allowed") in self.user_roles
		if t.get("approver_type") == "User":
			return t.get("allowed") == user
		return False


def _original_submitter(doc) -> str:
	from permission_manager.permission_manager.workflow import get_original_submitter

	try:
		return get_original_submitter(doc) or doc.owner
	except Exception:
		return doc.owner


def _user_info(user: str) -> dict:
	full_name = frappe.db.get_value("User", user, "full_name") if user else None
	return {"name": user, "full_name": full_name or user}


def _happy_path(routes: list, status: dict, start: str) -> list:
	"""Fewest steps from `start` to a submitted state over routes whose condition holds,
	moving forward only; else as far as such routes go.

	Returns [{state, via: {from, action, to} | None}].
	"""
	edges = {}
	for r in routes:
		if r["live"] and not r["back"] and r["from"] != r["to"]:
			edges.setdefault(r["from"], []).append(r)

	finals = {s for s, st in status.items() if st == "1"}
	if not finals:
		finals = {s for s in status if s not in edges and s != start}

	parent = {start: None}
	order, queue = [start], [start]
	hit = start if start in finals else None
	while queue and not hit:
		cur = queue.pop(0)
		for r in edges.get(cur, []):
			nxt = r["to"]
			if nxt in parent:
				continue
			parent[nxt] = (cur, r)
			order.append(nxt)
			if nxt in finals:
				hit = nxt
				break
			queue.append(nxt)

	steps, node = [], hit or order[-1]
	while node is not None:
		link = parent.get(node)
		steps.append(
			{
				"state": node,
				"via": {"from": link[1]["from"], "action": link[1]["action"], "to": link[1]["to"]} if link else None,
			}
		)
		node = link[0] if link else None
	steps.reverse()
	return steps
