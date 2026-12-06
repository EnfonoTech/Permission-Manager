# permission_manager/permission_manager/api/approval_group.py
"""Account-driven, config-driven approval routing (company-agnostic).

Two pieces:
  1. Stamping — the approval group of a transaction is derived from the ACCOUNT on
     its lines (tag accounts with `custom_approval_group`, no account numbers).
  2. Chains as data — each group's approver chain lives in the **PM Approval Group**
     doctype (ordered `stages` of roles). `rebuild_approval_workflows()` regenerates
     the Purchase Order, Purchase Invoice, Journal Entry and Payment Entry PM Workflows
     from those configs, so admins change who approves by editing data — never code.

Routing summary:
  * Purchase Invoice — by account group (service), currency (local/import), or Asset item.
  * Purchase Order   — the Asset chain for fixed-asset POs; else, like the invoice, the chain of
                       the group a SERVICE line's expense account carries; else, in the company's
                       own currency, PO Approver (Branch Head where the site has no such role);
                       in another currency, the buyer's assistant first and then the foreign
                       approver (see apply_po_foreign_two_step).
  * Journal Entry    — by Journal Entry Template.
  * Payment Entry    — by supplier-payment category (advance vs PI payment).
"""

import re

import frappe
from frappe.utils import cint, cstr

FIELD = "custom_approval_group"

# ── Fixed (non-group) routing constants ──────────────────────────────────────
PI_INITIATE_ROLE = "Purchase User"          # creates + sends the invoice
PI_LOCAL_ROLE = "Purchase Assistant"        # material, company currency (and returns)
PI_IMPORT_ROLE = "Purchase Approver"        # material, foreign currency
# `Purchase Manager` is an ERPNext built-in granted to everyone who touches buying, which is
# the reason a dedicated approver role exists at all. Sites that never created the dedicated
# role fall back to the built-in, so this can never generate a transition naming a role that
# does not exist there.
PI_IMPORT_ROLE_FALLBACK = "Purchase Manager"
# A normal Purchase Order is approved by `PO Approver` when the site has created that role (one
# named person or a small team, whatever the branch), else by `Branch Head` as before.
PO_APPROVER_ROLE = "PO Approver"
PO_APPROVER_FALLBACK = "Branch Head"
JE_INITIATE_ROLE = "Accounts User"          # creates + sends / submits normal JVs

# Journal templates that need no approval at all: the initiator (or an Accountant) submits
# them exactly like an untemplated JV. Without this list, ANY template routes to Pending Dept
# while the exits from Pending Dept are generated per Approval Group — so a template nobody is
# configured to approve strands there with no transition out. VAT PAYABLE is a computed
# statutory posting the accounts team raises and owns, so it goes straight through.
JE_DIRECT_TEMPLATES = ("VAT PAYABLE",)

# An Accountant may submit a direct template even without the Accounts User role.
JE_DIRECT_EXTRA_ROLE = "Accountant"

# Fixed-asset PI/PO route through this group (Dept Head → GM → Accountant); seeded
# as a normal PM Approval Group so the same generic multi-stage engine builds it.
ASSET_GROUP = "Asset"

# ── Payment Entry (supplier payments) — category-routed ───────────────────────
PE_INITIATE_ROLE = "Accounts User"          # drafts + sends the payment (accounts doc)
PE_CHAINS = {
	"Advance":     ["Purchase Manager", "Finance Manager", "Accountant"],   # PO ref OR unallocated prepay
	"PI Payment":  ["Finance Manager", "Accountant"],                       # allocated to a PI (material/service/due)
}
PE_COND = {
	"Advance":     'doc.custom_payment_category == "Advance"',
	# Materials (stock) and Service PI payments share one chain; label kept for reporting.
	"PI Payment":  '(doc.custom_payment_category == "Materials") or (doc.custom_payment_category == "Service")',
}


# ═══════════════════════════ stamping ════════════════════════════════════════
def account_group(account: str) -> str:
	"""Approval group for an account, inheriting from ancestor accounts."""
	seen = set()
	while account and account not in seen:
		seen.add(account)
		row = frappe.get_cached_value("Account", account, [FIELD, "parent_account"], as_dict=True)
		if not row:
			return ""
		if row.get(FIELD):
			return row.get(FIELD)
		account = row.get("parent_account")
	return ""


def _has_asset_group():
	return frappe.db.exists("PM Approval Group", ASSET_GROUP)


def stamp_purchase_invoice(doc, method=None):
	"""before_save(Purchase Invoice): set custom_approval_group. Fixed-asset lines route
	via the 'Asset' chain (takes priority); otherwise the first expense line whose account
	(or an ancestor) carries a group. Empty = normal material."""
	if not frappe.db.has_column("Account", FIELD):
		return
	group = ""
	# Asset items take priority — Dept Head → GM → Accountant.
	for item in (doc.get("items") or []):
		if item.get("is_fixed_asset") and _has_asset_group():
			group = ASSET_GROUP
			break
	if not group:
		for item in (doc.get("items") or []):
			acc = item.get("expense_account")
			if acc:
				g = account_group(acc)
				if g:
					group = g
					break
	doc.set(FIELD, group)


# A Purchase Order is routed when it is sent; once it waits in a chain, the group it went with stays.
# Stamped again at a later save (an approver's edit, an account tagged meanwhile), it could move to a
# group whose stage is not the state it waits in, and no transition would lead it out.
_PO_OPEN_STATES = ("", "Draft", "Rejected")


def _is_service_line(item) -> bool:
	"""A line for a non-stock item that is not a fixed asset: the kind of line a Purchase Invoice
	routes by its expense account. A stock line is left out, because on an order its expense
	account is only a default (Cost of Goods Sold), not where the purchase will be booked."""
	if item.get("is_fixed_asset") or not item.get("item_code"):
		return False
	row = frappe.get_cached_value("Item", item.get("item_code"), ["is_stock_item"], as_dict=True)
	return bool(row) and not cint(row.get("is_stock_item"))


def _line_expense_account(item, company) -> str:
	"""The line's expense account, or the one the item defaults to when the line has none (a line
	added by an import or a mapping may come without it)."""
	if item.get("expense_account"):
		return item.get("expense_account")
	from erpnext.setup.doctype.item_group.item_group import get_item_group_defaults
	from erpnext.stock.doctype.item.item import get_item_defaults

	code = item.get("item_code")
	return cstr(
		(get_item_defaults(code, company) or {}).get("expense_account")
		or (get_item_group_defaults(code, company) or {}).get("expense_account")
		or (company and frappe.get_cached_value("Company", company, "default_expense_account"))
	)


def stamp_purchase_order(doc, method=None):
	"""before_save(Purchase Order): set custom_approval_group, the way a Purchase Invoice is stamped.
	Fixed-asset lines route via the 'Asset' chain (takes priority); otherwise the first SERVICE line
	whose expense account (or an ancestor) carries a group with a chain. Empty = the normal flow
	(PO Approver). The group is decided while the order is a draft (or rejected) and kept after."""
	if not frappe.db.has_column("Purchase Order", FIELD):
		return
	before = doc.get_doc_before_save() if hasattr(doc, "get_doc_before_save") else None
	if before and cstr(before.get("workflow_state")) not in _PO_OPEN_STATES:
		return
	items = doc.get("items") or []
	group = ""
	for item in items:
		if item.get("is_fixed_asset") and _has_asset_group():
			group = ASSET_GROUP
			break
	if not group and frappe.db.has_column("Account", FIELD):
		routable = None
		for item in items:
			if not _is_service_line(item):
				continue
			acc = _line_expense_account(item, doc.get("company"))
			g = account_group(acc) if acc else ""
			if not g:
				continue
			# a tag naming a group with no chain would strand the order: it keeps the normal flow
			if routable is None:
				routable = set(_load_groups())
			if g in routable:
				group = g
				break
	doc.set(FIELD, group)


def stamp_payment_entry(doc, method=None):
	"""before_save(Payment Entry): categorise supplier payments so the workflow routes.
	  Materials — pays against a Purchase Invoice with no approval group (stock)
	  Service   — pays against a Purchase Invoice that carries an approval group
	  Advance   — pays against a Purchase Order, OR has no reference at all (an
	              unallocated / on-account prepayment sits as a supplier advance)
	'Due payment of suppliers' is a Purchase-Invoice settlement, so it falls under the
	PI-Payment (Materials/Service) chain — there is no separate Due category.
	Non-supplier payments (customer receipts, internal transfer) get no category and
	submit directly — they are never forced through the supplier-approval workflow."""
	if not frappe.db.has_column("Payment Entry", "custom_payment_category"):
		return
	cat = ""
	if doc.get("payment_type") == "Pay" and doc.get("party_type") == "Supplier":
		refs = doc.get("references") or []
		if any(r.get("reference_doctype") == "Purchase Invoice" for r in refs):
			# paying booked invoice(s) — materials, or service if a referenced PI has a group
			cat = "Materials"
			pis = [r.get("reference_name") for r in refs
			       if r.get("reference_doctype") == "Purchase Invoice" and r.get("reference_name")]
			if pis and frappe.db.has_column("Purchase Invoice", FIELD) and frappe.get_all(
					"Purchase Invoice", filters={"name": ["in", pis], FIELD: ["is", "set"]}, limit=1):
				cat = "Service"
		else:
			# references a Purchase Order, or nothing (unallocated) → on-account advance
			cat = "Advance"
	doc.set("custom_payment_category", cat)


# ═══════════════════════════ workflow generator ══════════════════════════════
def _st(state, ds, role):
	return {"state": state, "doc_status": ds, "edit_permission_type": "Role", "allow_edit": role}


def _t(state, action, nxt, role, cond=None, self_appr=0, attach=0, comment=0, rfc=0):
	r = {"state": state, "action": action, "next_state": nxt, "approver_type": "Role",
	     "allowed": role, "allow_self_approval": self_appr, "require_attachment": attach,
	     "require_comment": comment, "is_return_for_correction": rfc,
	     # provenance: this row belongs to the config and is replaced on every rebuild
	     "is_generated": 1}
	if cond:
		r["condition"] = cond
	return r


def _load_groups():
	"""{group_name: {"stages": [ {role, attach, comment, self_approval} ], "templates": [names]}}"""
	out = {}
	for g in frappe.get_all("PM Approval Group", filters={"disabled": 0},
	                        fields=["name", "group_name", "journal_templates"]):
		stages = frappe.get_all("PM Approval Group Stage", filters={"parent": g.name},
		                        fields=["approver_role", "require_attachment", "require_comment",
		                                "allow_self_approval"],
		                        order_by="idx asc")
		if not stages:
			continue
		templates = [t.strip() for t in (g.journal_templates or "").splitlines() if t.strip()]
		out[g.group_name] = {"stages": stages, "templates": templates}
	return out


def _ensure_masters(max_level):
	states = ["Draft", "Pending", "Pending Dept", "Pending Accounts", "Approved", "Rejected"]
	states += ["Pending L%d" % k for k in range(3, max_level + 1)]
	for s in states:
		if not frappe.db.exists("Workflow State", s):
			frappe.get_doc({"doctype": "Workflow State", "workflow_state_name": s}).insert(ignore_permissions=True)
	for a in ["Send for Approval", "Approve", "Reject", "Submit"]:
		if not frappe.db.exists("Workflow Action Master", a):
			frappe.get_doc({"doctype": "Workflow Action Master", "workflow_action_name": a}).insert(ignore_permissions=True)


def _pytuple(names):
	return "(" + ", ".join(["%r" % n for n in names]) + ("," if len(names) == 1 else "") + ")"


# Local vs import is decided against the invoice's OWN company currency, looked up when the
# condition is evaluated. It used to be the site's default company currency baked in as a
# literal ('BHD'), so on a site with a second company in another currency (Steel Force Oman,
# OMR) every invoice of that company routed as an import, and the workflow had to be copied
# per company. Workflow conditions may call frappe.db.get_value (get_workflow_safe_globals).
COMPANY_CURRENCY_EXPR = "frappe.db.get_value('Company', doc.company, 'default_currency')"


def _stage_states(entry_states, k):
	"""entry state for stage k (1-based). entry_states[0]=level1 ... then 'Pending Accounts', 'Pending L3'..."""
	if k <= len(entry_states):
		return entry_states[k - 1]
	return "Pending L%d" % k


# ── Rebuild safety: keep rows this config did not create ─────────────────────
# `_build` deletes the whole PM Workflow and re-inserts what the config generates. Sites hold
# routes the config cannot express — a role allowed to raise one specific journal template,
# currency-based routing — and those rows live only in the database. A rebuild used to take
# them with it, leaving the approval path quietly broken (Steel Force, 2026-07-25: Journal
# Entry lost its Counter Sale route, Purchase Order lost its currency routing).
#
# Which rows survive is decided by provenance, not by comparing shapes: every generated row
# carries is_generated=1, so anything without it was added by hand and is carried over. Rows
# predating this field have no stamp and so count as hand-added, which errs towards keeping
# them — but a legacy row identical to one the generator just produced is dropped, or the first
# rebuild after this field ships would duplicate every generated row it inherited.
# matrix_level is deliberately out: a generated row leaves it unset and the field defaults to 1
# in the database, so including it made every comparison fail
_ROW_KEY = ("state", "action", "next_state", "approver_type", "allowed", "condition")
_CHILD_META = {"name", "parent", "parentfield", "parenttype", "doctype", "idx",
               "owner", "creation", "modified", "modified_by", "docstatus"}


def _strip_meta(row):
	return {k: v for k, v in dict(row).items() if k not in _CHILD_META and v not in (None, "")}


def _signature(row):
	return tuple(cstr(row.get(f) or "").strip() for f in _ROW_KEY)


def _carry_over_manual_rows(existing, states, transitions):
	"""(extra_states, extra_transitions) to re-attach after regenerating `existing`."""
	old = frappe.get_all("PM Workflow Transition",
	                     filters={"parent": existing, "parenttype": "PM Workflow"},
	                     fields=["*"], order_by="idx asc")
	generated = {_signature(t) for t in transitions}

	kept, dropped, seen = [], [], set()
	for row in old:
		if cint(row.get("is_generated")):
			continue                       # config owns this row; the fresh generation replaces it
		if _signature(row) in generated:
			continue                       # identical to a row just generated: an unstamped legacy
			                               # copy, and re-adding it would duplicate the action
		if _signature(row) in seen:
			continue                       # the same hand-added route twice over; carry it once
		seen.add(_signature(row))
		# a row naming a role that no longer exists cannot be re-inserted
		if row.get("approver_type") == "Role" and row.get("allowed") \
				and not frappe.db.exists("Role", row.get("allowed")):
			dropped.append(row)
			continue
		kept.append(row)

	extra_states = []
	if kept:
		have = {cstr(s.get("state")) for s in states}
		old_states = {s["state"]: s for s in frappe.get_all(
			"PM Workflow Document State",
			filters={"parent": existing, "parenttype": "PM Workflow"}, fields=["*"])}
		for row in kept:
			# a carried transition is dead without the states it moves between:
			# PM Workflow.validate_docstatus throws on a transition whose state is missing
			for st in (row.get("state"), row.get("next_state")):
				if st and st not in have:
					extra_states.append(_strip_meta(old_states[st]) if st in old_states
					                    else {"state": st, "doc_status": "0"})
					have.add(st)

	if kept or dropped:
		describe = lambda r: " | ".join(cstr(r.get(f) or "") for f in
			("state", "action", "next_state", "allowed", "condition"))
		frappe.log_error(
			title="PM Workflow rebuild: %s" % existing,
			message=frappe.as_json({
				"carried_over_hand_added": [describe(r) for r in kept],
				"dropped_role_no_longer_exists": [describe(r) for r in dropped],
			}),
		)
	return extra_states, [_strip_meta(r) for r in kept]


def _common_workflow(document_type, workflow_name=None):
	"""The workflow this config owns for a doctype: ONE common workflow (no company).

	The workflow carrying the standard name is it, whatever company it was once bound to (a
	rebuild takes it over and makes it common). Failing that, the doctype's company-blank
	workflow. A company-specific copy under another name ("... Oman") is a site's own choice:
	it is never picked here, so a rebuild can no longer delete it in place of the common one and
	then fail on the duplicate name.
	"""
	if workflow_name and frappe.db.exists("PM Workflow", workflow_name):
		return workflow_name
	return frappe.db.get_value(
		"PM Workflow", {"document_type": document_type, "company": ["is", "not set"]}, "name")


def _warn_company_copies(document_type, keep):
	"""A company-specific workflow wins over the common one for its company
	(workflow.get_workflow_name), so an ACTIVE copy silently keeps that company off the
	regenerated routing. Say so instead of touching it."""
	copies = frappe.get_all(
		"PM Workflow",
		filters={"document_type": document_type, "name": ["!=", keep], "is_active": 1,
		         "company": ["is", "set"]},
		fields=["name", "company"])
	if copies:
		frappe.log_error(
			title="PM Workflow rebuild: company copies of %s" % document_type,
			message=frappe.as_json({
				"common_workflow": keep,
				"active_company_copies_override_it": [
					"%s (%s)" % (c.name, c.company) for c in copies],
			}),
		)


def _build(document_type, workflow_name, states, transitions):
	ex = _common_workflow(document_type, workflow_name)
	# whether approval emails fire is an operational switch a site flips — Steel Force has it off
	# while no outgoing account is configured — not something this config derives, so a rebuild
	# must leave it as it found it. The same goes for whether the workflow is active at all: a
	# site that switched one off (Steel Force: Payment Entry) must not find it back on after a
	# migrate or an approval-group save.
	send_email_alert = cint(frappe.db.get_value("PM Workflow", ex, "send_email_alert")) if ex else 1
	is_active = cint(frappe.db.get_value("PM Workflow", ex, "is_active")) if ex else 1
	extra_states, extra_transitions = (
		_carry_over_manual_rows(ex, states, transitions) if ex else ([], []))
	if ex:
		frappe.delete_doc("PM Workflow", ex, force=1)
	doc = frappe.get_doc({
		"doctype": "PM Workflow", "workflow_name": workflow_name, "document_type": document_type,
		"is_active": is_active, "workflow_state_field": "workflow_state",
		"send_email_alert": send_email_alert,
		"states": states + extra_states, "transitions": transitions + extra_transitions,
	})
	doc.insert(ignore_permissions=True)
	_make_common(doc.name)
	_warn_company_copies(document_type, workflow_name)


def _make_common(workflow_name):
	"""Clear the company Frappe stamps on insert.

	An empty Link is filled with the inserting user's default on insert (Document._set_defaults ->
	the "company" default), so every generated workflow was bound to the company of whoever ran
	the rebuild — Steel Force's all carried Trading WLL, and a rebuild by an Oman user would have
	bound them to Oman. The engine reads only the parent's company; the rows' are cleared too so
	the screen does not suggest otherwise."""
	frappe.db.set_value("PM Workflow", workflow_name, "company", None, update_modified=False)
	for child in ("PM Workflow Document State", "PM Workflow Transition"):
		if frappe.get_meta(child).has_field("company"):
			frappe.db.set_value(child, {"parent": workflow_name, "parenttype": "PM Workflow"},
			                    "company", None, update_modified=False)
	frappe.clear_document_cache("PM Workflow", workflow_name)


def _group_stage_transitions(groups, cond_for, level1_state, level2_plus):
	"""Generate per-group multi-stage approve/reject transitions.
	level1_state = state where stage 1 acts; level2_plus = list starting at stage-2 state."""
	entry = [level1_state] + level2_plus
	tx = []
	for gname, cfg in groups.items():
		stages = cfg["stages"]
		cond = cond_for(gname, cfg)
		if not cond:
			continue
		n = len(stages)
		for i, sd in enumerate(stages, start=1):
			state = _stage_states(entry, i)
			nxt = "Approved" if i == n else _stage_states(entry, i + 1)
			role = sd["approver_role"]
			# self-approval is off unless the stage asks for it: an approver clearing their own
			# document collapses the chain to one person, so it stays opt-in per stage
			tx.append(_t(state, "Approve", nxt, role, cond=cond,
			             attach=int(sd.get("require_attachment") or 0),
			             self_appr=int(sd.get("allow_self_approval") or 0)))
			tx.append(_t(state, "Reject", "Rejected", role, cond=cond, rfc=1, comment=1))
	return tx


def _max_level(groups):
	return max([len(c["stages"]) for c in groups.values()] + [2])


def pi_import_role() -> str:
	"""The role that approves a foreign-currency material invoice.

	Resolved rather than constant so a site that never created the dedicated approver role
	keeps the previous built-in behaviour instead of generating a transition pointing at a
	Role that does not exist there.
	"""
	if frappe.db.exists("Role", PI_IMPORT_ROLE):
		return PI_IMPORT_ROLE
	return PI_IMPORT_ROLE_FALLBACK


def _build_pi(groups):
	cur = COMPANY_CURRENCY_EXPR
	imp = pi_import_role()
	LOCAL = "doc.is_return or ((not doc.custom_approval_group) and doc.currency == %s)" % cur
	IMPORT = "(not doc.custom_approval_group) and (not doc.is_return) and doc.currency != %s" % cur
	tx = [
		# every Purchase Invoice goes up with its supplier bill attached, group or no group
		_t("Draft", "Send for Approval", "Pending", PI_INITIATE_ROLE, self_appr=1, attach=1),
		_t("Pending", "Approve", "Approved", PI_LOCAL_ROLE, cond=LOCAL),
		_t("Pending", "Reject", "Rejected", PI_LOCAL_ROLE, cond=LOCAL, rfc=1, comment=1),
		_t("Pending", "Approve", "Approved", imp, cond=IMPORT),
		_t("Pending", "Reject", "Rejected", imp, cond=IMPORT, rfc=1, comment=1),
	]
	tx += _group_stage_transitions(
		groups, lambda g, c: "doc.custom_approval_group == %r" % g,
		"Pending", ["Pending Accounts"] + ["Pending L%d" % k for k in range(3, _max_level(groups) + 1)])
	tx.append(_t("Rejected", "Send for Approval", "Pending", PI_INITIATE_ROLE, self_appr=1, attach=1))
	states = [_st("Draft", "0", PI_INITIATE_ROLE), _st("Pending", "0", "Purchase Manager"),
	          _st("Pending Accounts", "0", "Accountant"),
	          _st("Approved", "1", "Purchase Manager"), _st("Rejected", "0", PI_INITIATE_ROLE)]
	for k in range(3, _max_level(groups) + 1):
		states.append(_st("Pending L%d" % k, "0", "Accountant"))
	_build("Purchase Invoice", "Purchase Invoice Approval", states, tx)


def _build_je(groups):
	# Templates in JE_DIRECT_TEMPLATES submit like an untemplated JV; everything else routes.
	# With no direct templates configured these are the original two conditions, unchanged.
	direct = _pytuple(JE_DIRECT_TEMPLATES) if JE_DIRECT_TEMPLATES else None
	NORMAL = ("not doc.from_template or doc.from_template in %s" % direct) if direct else "not doc.from_template"
	ROUTED = ("doc.from_template and doc.from_template not in %s" % direct) if direct else "doc.from_template"
	tx = [
		_t("Draft", "Submit", "Approved", JE_INITIATE_ROLE, cond=NORMAL, self_appr=1),
		_t("Draft", "Send for Approval", "Pending Dept", JE_INITIATE_ROLE, cond=ROUTED, self_appr=1, attach=1),
	]
	if direct:
		# the accounts team owns these postings, so an Accountant can submit one even without
		# the Accounts User role
		DIRECT_ONLY = "doc.from_template in %s" % direct
		tx.append(_t("Draft", "Submit", "Approved", JE_DIRECT_EXTRA_ROLE, cond=DIRECT_ONLY, self_appr=1))
		tx.append(_t("Rejected", "Submit", "Approved", JE_DIRECT_EXTRA_ROLE, cond=DIRECT_ONLY, self_appr=1))
	def cond_for(g, c):
		return ("doc.from_template in %s" % _pytuple(c["templates"])) if c["templates"] else None
	tx += _group_stage_transitions(
		groups, cond_for,
		"Pending Dept", ["Pending Accounts"] + ["Pending L%d" % k for k in range(3, _max_level(groups) + 1)])
	tx.append(_t("Rejected", "Send for Approval", "Pending Dept", JE_INITIATE_ROLE, cond=ROUTED, self_appr=1, attach=1))
	tx.append(_t("Rejected", "Submit", "Approved", JE_INITIATE_ROLE, cond=NORMAL, self_appr=1))
	states = [_st("Draft", "0", JE_INITIATE_ROLE), _st("Pending Dept", "0", JE_INITIATE_ROLE),
	          _st("Pending Accounts", "0", "Accountant"),
	          _st("Approved", "1", JE_INITIATE_ROLE), _st("Rejected", "0", JE_INITIATE_ROLE)]
	for k in range(3, _max_level(groups) + 1):
		states.append(_st("Pending L%d" % k, "0", "Accountant"))
	_build("Journal Entry", "Journal Entry Approval", states, tx)


def po_approver_role() -> str:
	"""The role that approves a normal Purchase Order.

	Resolved rather than constant so a site that never created the PO Approver role keeps
	the Branch Head flow instead of generating a transition pointing at a Role that does not
	exist there (and a rebuild can never strand a PO on a role nobody holds)."""
	if frappe.db.exists("Role", PO_APPROVER_ROLE):
		return PO_APPROVER_ROLE
	return PO_APPROVER_FALLBACK


PO_WORKFLOW = "Purchase Order Approval"
# A route at Pending that does not look at the group is the normal one: it must not be open to an
# order that waits for its group's chain, or the normal approver could approve around the department.
PO_NO_GROUP = "not doc.custom_approval_group"


def _po_group_parts(groups):
	"""(states, transitions) of the group chains on the Purchase Order: every group, as on the
	invoice, stage 1 at Pending, then Pending Accounts, Pending L3 ..."""
	if not groups:
		return [], []
	maxl = _max_level(groups)
	tx = _group_stage_transitions(
		groups, lambda g, c: "doc.custom_approval_group == %r" % g,
		"Pending", ["Pending Accounts"] + ["Pending L%d" % k for k in range(3, maxl + 1)])
	states = [_st("Pending Accounts", "0", "Accountant")]
	for k in range(3, maxl + 1):
		states.append(_st("Pending L%d" % k, "0", "Accountant"))
	return states, tx


def _build_po(groups):
	"""Purchase Order: normal POs → PO Approver (Branch Head on a site without that role).
	Send requires a Quotation attachment UNLESS 'Verbal' is ticked (mandatory Verbal
	Comment stands in). A PO stamped with a group (Asset, or the group of a service line's
	expense account) routes through that group's chain instead."""
	VERBAL = "doc.custom_verbal"
	NOTVERBAL = "not doc.custom_verbal"
	approver = po_approver_role()
	tx = [
		_t("Draft", "Send for Approval", "Pending", "Purchase User", cond=VERBAL, self_appr=1),
		_t("Draft", "Send for Approval", "Pending", "Purchase User", cond=NOTVERBAL, self_appr=1, attach=1),
		_t("Pending", "Approve", "Approved", approver, cond=PO_NO_GROUP),
		_t("Pending", "Reject", "Rejected", approver, cond=PO_NO_GROUP, rfc=1, comment=1),
		_t("Rejected", "Send for Approval", "Pending", "Purchase User", cond=VERBAL, self_appr=1),
		_t("Rejected", "Send for Approval", "Pending", "Purchase User", cond=NOTVERBAL, self_appr=1, attach=1),
	]
	states = [_st("Draft", "0", "Purchase User"), _st("Pending", "0", approver),
	          _st("Approved", "1", "Purchase Manager"), _st("Rejected", "0", "Purchase User")]
	group_states, group_tx = _po_group_parts(groups)
	_build("Purchase Order", PO_WORKFLOW, states + group_states, tx + group_tx)
	# routes a site added by hand were carried over as they were
	guard_po_plain_routes()
	# the PO approver's rows above carry no currency: where the site has the foreign two-step flow
	# they are closed to a foreign order again
	apply_po_foreign_two_step()


def po_guarded_condition(condition):
	"""`condition` closed to an order that carries a group. A condition that already decides on the
	group is left as it is, so this is idempotent."""
	c = cstr(condition).strip()
	if FIELD in c:
		return condition
	return PO_NO_GROUP if not c else "(%s) and (%s)" % (PO_NO_GROUP, c)


def guard_po_plain_routes() -> int:
	"""Close every route at Pending that ignores the group (Steel Force has hand-added currency and
	finance hand-over routes there) to orders that carry one. Child rows are updated in place: the
	parent is never saved (a save could re-run another app's rebuild of its own steps)."""
	wf = _common_workflow("Purchase Order", PO_WORKFLOW)
	if not wf:
		return 0
	changed = 0
	for t in frappe.get_all("PM Workflow Transition",
	                        filters={"parent": wf, "parenttype": "PM Workflow", "state": "Pending"},
	                        fields=["name", "condition"]):
		new = po_guarded_condition(t.condition)
		if new != t.condition:
			frappe.db.set_value("PM Workflow Transition", t.name, "condition", new, update_modified=False)
			changed += 1
	if changed:
		frappe.clear_document_cache("PM Workflow", wf)
	return changed


def add_po_group_routes() -> int:
	"""Give the live Purchase Order workflow the group chains, in place, without a rebuild: missing
	states and transitions are inserted as rows, nothing is deleted. A rebuild would regenerate the
	whole workflow, and on a site where another app edited generated rows (sf_trading's finance
	hand-over) that would undo its edits."""
	wf = _common_workflow("Purchase Order", PO_WORKFLOW)
	groups = _load_groups()
	if not wf or not groups:
		return 0
	_ensure_masters(_max_level(groups))
	want_states, want_tx = _po_group_parts(groups)
	filters = {"parent": wf, "parenttype": "PM Workflow"}
	have_states = set(frappe.get_all("PM Workflow Document State", filters=filters, pluck="state"))
	have_tx = {_signature(t) for t in frappe.get_all("PM Workflow Transition", filters=filters,
	                                                 fields=list(_ROW_KEY))}
	added = 0
	for child, parentfield, rows, present, key in (
			("PM Workflow Document State", "states", want_states, have_states, lambda r: r["state"]),
			("PM Workflow Transition", "transitions", want_tx, have_tx, _signature)):
		last = frappe.get_all(child, filters=filters, fields=["idx"], order_by="idx desc", limit=1)
		idx = cint(last[0].idx) if last else 0
		for row in rows:
			if key(row) in present:
				continue
			idx += 1
			doc = frappe.new_doc(child)
			doc.update(row)
			doc.update({"parent": wf, "parenttype": "PM Workflow", "parentfield": parentfield, "idx": idx})
			doc.db_insert()
			present.add(key(row))
			added += 1
	if added:
		frappe.clear_document_cache("PM Workflow", wf)
	return added


# ── Foreign-currency orders: two approvals ───────────────────────────────────
# An order in a currency other than its company's is approved by the buyer's assistant first and then by
# the role that approves foreign-currency invoices; an order in the company's own currency keeps its one
# approval by the PO approver. Steel Force had the first half by hand (an assistant route for foreign
# orders beside the PO approver's route for local ones, rows that live only in its database), but the
# PO approver's generated route names no currency, so it could approve a foreign order on its own and the
# assistant's approval went straight to Approved.
#
# Done in place, as add_po_group_routes does, and kept across a rebuild: the rows it adds are not
# generated (so a rebuild carries them over, and the second state with them), and `_build_po` closes the
# generated PO approver rows to local orders again. A site is switched on by the patch only when it already
# tells foreign orders from local ones at Pending; a rebuild never switches a site on.
PO_FIRST_ROLE = PI_LOCAL_ROLE
PO_SECOND_STATE = "Pending Purchase Approver"
PO_FINANCE_STATE = "Pending Finance"
PO_LOCAL = "doc.currency == %s" % COMPANY_CURRENCY_EXPR
PO_FOREIGN = "doc.currency != %s" % COMPANY_CURRENCY_EXPR
# the stamp sf_trading's finance rules put on an order that goes to Finance after its approval
PO_FINANCE_RULE = 'doc.get("custom_finance_rule")'
PO_NO_FINANCE_RULE = 'not doc.get("custom_finance_rule")'

_CURRENCY_TEST = re.compile(r"doc\.currency\s*(==|!=)")
_FOREIGN_TEST = re.compile(r"doc\.currency\s*!=")
_GROUP_CHAIN = re.compile(r"custom_approval_group\s*==")


def po_foreign_roles():
	"""(first, second) approving roles of a foreign-currency order, or None: a site that lacks one of the
	two roles keeps its single approval (the invoice's own fallback to Purchase Manager makes no sense
	for a second approval, so the dedicated role is required)."""
	if frappe.db.exists("Role", PO_FIRST_ROLE) and frappe.db.exists("Role", PI_IMPORT_ROLE):
		return PO_FIRST_ROLE, PI_IMPORT_ROLE
	return None


def po_local_condition(condition):
	"""`condition` closed to an order in its company's own currency. A condition that already tests the
	currency is left as it is, so this is idempotent."""
	c = cstr(condition).strip()
	if _CURRENCY_TEST.search(c):
		return condition
	return PO_LOCAL if not c else "(%s) and (%s)" % (PO_LOCAL, c)


def po_has_foreign_route(wf=None) -> bool:
	"""Does the live Purchase Order workflow already give the assistant a route for foreign orders at
	Pending? That is what marks a site that tells the two apart."""
	wf = wf or _common_workflow("Purchase Order", PO_WORKFLOW)
	if not wf:
		return False
	for t in frappe.get_all("PM Workflow Transition",
	                        filters={"parent": wf, "parenttype": "PM Workflow", "state": "Pending",
	                                 "allowed": PO_FIRST_ROLE},
	                        fields=["condition"]):
		if _FOREIGN_TEST.search(cstr(t.condition)):
			return True
	return False


def _ensure_state_master(state):
	if not frappe.db.exists("Workflow State", state):
		frappe.get_doc({"doctype": "Workflow State", "workflow_state_name": state}).insert(ignore_permissions=True)


def _append_row(wf, child, parentfield, row):
	"""Add one child row to the live workflow without saving the parent."""
	last = frappe.get_all(child, filters={"parent": wf, "parenttype": "PM Workflow"},
	                      fields=["idx"], order_by="idx desc", limit=1)
	doc = frappe.new_doc(child)
	doc.update(row)
	doc.update({"parent": wf, "parenttype": "PM Workflow", "parentfield": parentfield,
	            "idx": (cint(last[0].idx) if last else 0) + 1})
	# an empty Link is filled with the acting user's default company on new_doc; the engine reads the
	# parent's company only, and the rows' are kept clear (see _make_common)
	if frappe.get_meta(child).has_field("company"):
		doc.company = None
	doc.db_insert()


def _hand_row(*args, **kwargs):
	"""A row the config does not own: a rebuild carries it over instead of regenerating it."""
	return dict(_t(*args, **kwargs), is_generated=0)


def apply_po_foreign_two_step(enable=False) -> int:
	"""Foreign-currency orders (a currency other than the order's company's, no approval group): the
	assistant approves at Pending, the order then waits at `Pending Purchase Approver`, and the foreign
	approver approves it from there. Local orders keep the one approval by the PO approver.

	Rows changed or added, in place, the parent never saved:
	  * the assistant's foreign Approve goes to the second state instead of Approved / Pending Finance
	    (missing assistant routes are added);
	  * the plain approver's routes at Pending (PO Approver; Branch Head where the site's workflow still
	    names it) are closed to local orders, so it cannot approve a foreign order around the assistant;
	  * the second state's Approve / Reject for the foreign approver, with the Finance hand-over where the
	    site has that state.

	Idempotent. Without `enable`, a workflow that has no second state yet is left alone (a rebuild must
	never switch a site on). Returns the number of rows changed or added."""
	wf = _common_workflow("Purchase Order", PO_WORKFLOW)
	roles = po_foreign_roles()
	if not wf or not roles:
		return 0
	first, second = roles
	filters = {"parent": wf, "parenttype": "PM Workflow"}
	states = set(frappe.get_all("PM Workflow Document State", filters=filters, pluck="state"))
	if "Pending" not in states or (PO_SECOND_STATE not in states and not enable):
		return 0
	rows = frappe.get_all("PM Workflow Transition", filters=filters,
	                      fields=["name", "state", "action", "next_state", "allowed", "condition"])
	changed = 0

	def update(row, **values):
		nonlocal changed
		frappe.db.set_value("PM Workflow Transition", row.name, values, update_modified=False)
		changed += 1

	def add(row):
		nonlocal changed
		_append_row(wf, "PM Workflow Transition", "transitions", row)
		changed += 1

	if PO_SECOND_STATE not in states:
		_ensure_state_master(PO_SECOND_STATE)
		_append_row(wf, "PM Workflow Document State", "states", _st(PO_SECOND_STATE, "0", second))
		states.add(PO_SECOND_STATE)
		changed += 1

	# 1. the assistant's approval of a foreign order goes on to the second state
	foreign_first = [t for t in rows if t.state == "Pending" and t.allowed == first
	                 and _FOREIGN_TEST.search(cstr(t.condition))]
	for t in foreign_first:
		if t.action == "Approve" and t.next_state in ("Approved", PO_FINANCE_STATE):
			update(t, next_state=PO_SECOND_STATE)
	if not any(t.action == "Approve" for t in foreign_first):
		add(_hand_row("Pending", "Approve", PO_SECOND_STATE, first, cond="(%s) and (%s)" % (PO_NO_GROUP, PO_FOREIGN)))
	if not any(t.action == "Reject" for t in foreign_first):
		add(_hand_row("Pending", "Reject", "Rejected", first, cond="(%s) and (%s)" % (PO_NO_GROUP, PO_FOREIGN),
		              rfc=1, comment=1))

	# 2. the plain approver (PO Approver, or whoever the site's workflow still names, Branch Head) no longer
	# acts on a foreign order at Pending: every route there that is not a group's own chain and is not the
	# assistant's or the foreign approver's is closed to local orders
	for t in rows:
		if t.state != "Pending" or t.allowed in (first, second) or _GROUP_CHAIN.search(cstr(t.condition)):
			continue
		new = po_local_condition(t.condition)
		if new != t.condition:
			update(t, condition=new)

	# 3. the second approval
	finance = PO_FINANCE_STATE in states
	present = {(t.action, t.next_state) for t in rows if t.state == PO_SECOND_STATE and t.allowed == second}
	if ("Approve", "Approved") not in present:
		add(_hand_row(PO_SECOND_STATE, "Approve", "Approved", second, cond=PO_NO_FINANCE_RULE if finance else None))
	if ("Reject", "Rejected") not in present:
		add(_hand_row(PO_SECOND_STATE, "Reject", "Rejected", second, rfc=1, comment=1))
	if finance and ("Approve", PO_FINANCE_STATE) not in present:
		add(_hand_row(PO_SECOND_STATE, "Approve", PO_FINANCE_STATE, second, cond=PO_FINANCE_RULE))

	if changed:
		frappe.clear_document_cache("PM Workflow", wf)
	return changed


def _build_payment_entry():
	"""Payment Entry: supplier payments route by category (stamped on custom_payment_category).
	Non-supplier payments (no category) submit directly, so customer receipts / internal
	transfers are never dragged through the supplier-approval flow."""
	pe_groups = {
		k: {"stages": [{"approver_role": r, "require_attachment": 0, "require_comment": 0} for r in chain],
		    "templates": []}
		for k, chain in PE_CHAINS.items()
	}
	maxl = _max_level(pe_groups)
	CAT = "doc.custom_payment_category"          # truthy → a supplier category was stamped
	NOCAT = "not doc.custom_payment_category"     # receipts / internal / uncategorised
	tx = [
		_t("Draft", "Submit", "Approved", PE_INITIATE_ROLE, cond=NOCAT, self_appr=1),
		_t("Draft", "Send for Approval", "Pending", PE_INITIATE_ROLE, cond=CAT, self_appr=1, attach=1),
	]
	tx += _group_stage_transitions(
		pe_groups, lambda g, c: PE_COND[g],
		"Pending", ["Pending Accounts"] + ["Pending L%d" % k for k in range(3, maxl + 1)])
	tx.append(_t("Rejected", "Submit", "Approved", PE_INITIATE_ROLE, cond=NOCAT, self_appr=1))
	tx.append(_t("Rejected", "Send for Approval", "Pending", PE_INITIATE_ROLE, cond=CAT, self_appr=1, attach=1))
	states = [_st("Draft", "0", PE_INITIATE_ROLE), _st("Pending", "0", "Finance Manager"),
	          _st("Pending Accounts", "0", "Accountant"),
	          _st("Approved", "1", "Accountant"), _st("Rejected", "0", PE_INITIATE_ROLE)]
	for k in range(3, maxl + 1):
		states.append(_st("Pending L%d" % k, "0", "Accountant"))
	_build("Payment Entry", "Payment Entry Approval", states, tx)


_WORKFLOW_NAMES = {
	"Purchase Order": "Purchase Order Approval",
	"Purchase Invoice": "Purchase Invoice Approval",
	"Journal Entry": "Journal Entry Approval",
	"Payment Entry": "Payment Entry Approval",
}


def _grant_perms(doctypes=("Purchase Order", "Purchase Invoice", "Journal Entry", "Payment Entry")):
	"""Give every role used in the workflows of `doctypes` the DocType perms it needs, so
	apply_workflow (which saves/submits AS the acting user) doesn't hit PermissionError."""
	from frappe.permissions import add_permission, update_permission_property

	def has(dt, role, ptype):
		for src in ("Custom DocPerm", "DocPerm"):
			for r in frappe.get_all(src, {"parent": dt, "role": role, "permlevel": 0}, [ptype]):
				if r.get(ptype):
					return True
		return False

	for dt in doctypes:
		wf = _common_workflow(dt, _WORKFLOW_NAMES.get(dt))
		if not wf:
			continue
		d = frappe.get_doc("PM Workflow", wf)
		ds = {s.state: str(s.doc_status) for s in d.states}
		roles, creators, submitters = set(s.allow_edit for s in d.states if s.allow_edit), set(), set()
		for t in d.transitions:
			roles.add(t.allowed)
			if t.state == "Draft":
				creators.add(t.allowed)
			if ds.get(t.next_state) == "1":
				submitters.add(t.allowed)
		for role in roles:
			if not frappe.db.exists("Role", role):
				continue
			if not has(dt, role, "write"):
				add_permission(dt, role, 0)
				update_permission_property(dt, role, 0, "read", 1, validate=False)
				update_permission_property(dt, role, 0, "write", 1, validate=False)
			if role in creators and not has(dt, role, "create"):
				add_permission(dt, role, 0)
				update_permission_property(dt, role, 0, "create", 1, validate=False)
			if role in submitters and not has(dt, role, "submit"):
				add_permission(dt, role, 0)
				update_permission_property(dt, role, 0, "submit", 1, validate=False)


def rebuild_approval_workflows():
	"""Regenerate the Purchase Invoice + Journal Entry PM Workflows from PM Approval
	Group configs. Safe to call repeatedly (idempotent rebuild)."""
	groups = _load_groups()
	# Payment Entry chains are up to 3 deep, so ensure Pending L3 masters exist even
	# when no account group reaches level 3.
	_ensure_masters(max(_max_level(groups) if groups else 2, 3))
	_build_po(groups)
	_build_pi(groups)
	_build_je(groups)
	_build_payment_entry()
	_grant_perms()
	frappe.db.commit()
	frappe.clear_cache()


@frappe.whitelist()
def sync_approval_workflows():
	"""Manual trigger (button / bench execute)."""
	frappe.only_for(("System Manager", "Administrator"))
	rebuild_approval_workflows()
	return "Approval workflows rebuilt from PM Approval Group configs."
