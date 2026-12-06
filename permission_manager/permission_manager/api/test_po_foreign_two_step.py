# permission_manager/permission_manager/api/test_po_foreign_two_step.py
"""A foreign-currency Purchase Order is approved by the assistant first, then by the foreign approver.

The first class needs no site. The second works on the site's own Purchase Order workflow inside a savepoint
that is rolled back, and decides each order the way the engine does: it asks the engine's own
is_transition_condition_satisfied about every row.
"""

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from permission_manager.permission_manager.api import approval_group as ag
from permission_manager.permission_manager.workflow import is_transition_condition_satisfied


class Order:
	"""What the engine reads of a document when it decides a condition: as_dict."""

	def __init__(self, **values):
		self.values = values

	def as_dict(self):
		return frappe._dict(self.values)


class TestLocalCondition(FrappeTestCase):
	def test_empty_condition_becomes_the_local_test(self):
		self.assertEqual(ag.po_local_condition(None), ag.PO_LOCAL)
		self.assertEqual(ag.po_local_condition("  "), ag.PO_LOCAL)

	def test_a_condition_without_currency_is_wrapped(self):
		cond = "not doc.custom_approval_group"
		self.assertEqual(ag.po_local_condition(cond), "(%s) and (%s)" % (ag.PO_LOCAL, cond))

	def test_a_condition_that_tests_the_currency_is_left(self):
		for cond in (ag.PO_LOCAL, "(not doc.custom_approval_group) and (%s)" % ag.PO_FOREIGN,
		             "doc.currency=='USD'", "doc.currency  !=  'USD'"):
			self.assertEqual(ag.po_local_condition(cond), cond)

	def test_idempotent(self):
		once = ag.po_local_condition(ag.PO_NO_GROUP)
		self.assertEqual(ag.po_local_condition(once), once)

	def test_local_and_foreign_are_opposites(self):
		self.assertEqual(ag.PO_LOCAL.replace("==", "!="), ag.PO_FOREIGN)


class TestOnTheSite(FrappeTestCase):
	"""apply_po_foreign_two_step and a rebuild on this site's Purchase Order workflow, rolled back."""

	def setUp(self):
		self.wf = ag._common_workflow("Purchase Order", ag.PO_WORKFLOW)
		if not self.wf:
			self.skipTest("no Purchase Order workflow on this site")
		frappe.db.savepoint("po_foreign_two_step")
		for role in (ag.PO_FIRST_ROLE, ag.PI_IMPORT_ROLE):
			if not frappe.db.exists("Role", role):
				frappe.get_doc({"doctype": "Role", "role_name": role}).insert(ignore_permissions=True)
		self.company = frappe.get_all("Company", fields=["name", "default_currency"], limit=1)[0]
		self.first, self.second = ag.PO_FIRST_ROLE, ag.PI_IMPORT_ROLE
		# whoever the site's workflow names for a plain approval at Pending: PO Approver on Steel Force,
		# Branch Head where the swap was never made
		self.plain = {r.allowed for r in self._rows() if r.state == "Pending" and r.action == "Approve"
		              and r.next_state == "Approved" and r.allowed not in (self.first, self.second)
		              and not ag._GROUP_CHAIN.search(r.condition or "")} or {ag.po_approver_role()}
		self.approver = sorted(self.plain)[0]

	def tearDown(self):
		frappe.db.rollback(save_point="po_foreign_two_step")
		frappe.clear_document_cache("PM Workflow", self.wf)

	def _rows(self):
		wf = ag._common_workflow("Purchase Order", ag.PO_WORKFLOW)
		return frappe.get_all("PM Workflow Transition", filters={"parent": wf, "parenttype": "PM Workflow"},
		                      fields=["state", "action", "next_state", "allowed", "condition", "is_generated"])

	def _decide(self, state, action, currency=None, **doc):
		"""{(role, next state)} that can take `action` on an order waiting at `state`."""
		order = {"company": self.company.name, "currency": currency or self.company.default_currency,
		         "custom_approval_group": None, "custom_finance_rule": None, "custom_verbal": 0}
		order.update(doc)
		out = set()
		for r in self._rows():
			if r.state == state and r.action == action and is_transition_condition_satisfied(r, Order(**order)):
				out.add((r.allowed, r.next_state))
		return out

	def _foreign(self):
		return "XYZ" if self.company.default_currency != "XYZ" else "ABC"

	def test_local_order_keeps_its_single_approval(self):
		ag.apply_po_foreign_two_step(enable=True)
		approve = self._decide("Pending", "Approve")
		self.assertIn((self.approver, "Approved"), approve)
		self.assertFalse([a for a in approve if a[0] in (self.first, self.second)])
		self.assertIn((self.approver, "Rejected"), self._decide("Pending", "Reject"))

	def test_foreign_order_goes_assistant_then_foreign_approver(self):
		ag.apply_po_foreign_two_step(enable=True)
		foreign = self._foreign()
		self.assertEqual(self._decide("Pending", "Approve", foreign), {(self.first, ag.PO_SECOND_STATE)})
		self.assertEqual({a[0] for a in self._decide("Pending", "Reject", foreign)}, {self.first})
		self.assertEqual(self._decide(ag.PO_SECOND_STATE, "Approve", foreign), {(self.second, "Approved")})
		self.assertEqual(self._decide(ag.PO_SECOND_STATE, "Reject", foreign), {(self.second, "Rejected")})

	def test_the_plain_approver_cannot_act_on_a_foreign_order_at_pending(self):
		ag.apply_po_foreign_two_step(enable=True)
		for action in ("Approve", "Reject"):
			self.assertFalse([a for a in self._decide("Pending", action, self._foreign()) if a[0] in self.plain])

	def test_a_group_order_follows_its_chain_in_any_currency(self):
		ag.apply_po_foreign_two_step(enable=True)
		groups = ag._load_groups()
		if not groups:
			self.skipTest("no approval group on this site")
		group = next(iter(groups))
		for currency in (None, self._foreign()):
			approve = self._decide("Pending", "Approve", currency, custom_approval_group=group)
			self.assertTrue(approve)
			self.assertFalse([a for a in approve if a[0] in self.plain | {self.first, self.second}])

	def test_finance_hand_over_follows_the_second_approval(self):
		states = frappe.get_all("PM Workflow Document State", filters={"parent": self.wf}, pluck="state")
		if ag.PO_FINANCE_STATE not in states:
			self.skipTest("no Pending Finance state on this site")
		ag.apply_po_foreign_two_step(enable=True)
		self.assertEqual(self._decide(ag.PO_SECOND_STATE, "Approve", self._foreign(), custom_finance_rule="R"),
		                 {(self.second, ag.PO_FINANCE_STATE)})
		self.assertEqual(self._decide(ag.PO_SECOND_STATE, "Approve", self._foreign()), {(self.second, "Approved")})

	def test_second_state_is_editable_by_the_foreign_approver(self):
		ag.apply_po_foreign_two_step(enable=True)
		row = frappe.get_all("PM Workflow Document State",
		                     filters={"parent": self.wf, "state": ag.PO_SECOND_STATE},
		                     fields=["doc_status", "allow_edit"])
		self.assertEqual(len(row), 1)
		self.assertEqual((str(row[0].doc_status), row[0].allow_edit), ("0", self.second))

	def test_nothing_is_added_twice(self):
		ag.apply_po_foreign_two_step(enable=True)
		before = len(self._rows())
		self.assertEqual(ag.apply_po_foreign_two_step(enable=True), 0)
		self.assertEqual(ag.apply_po_foreign_two_step(), 0)
		self.assertEqual(len(self._rows()), before)

	def test_a_rebuild_call_does_not_switch_a_site_on(self):
		self.assertEqual(ag.apply_po_foreign_two_step(), 0)
		self.assertNotIn(ag.PO_SECOND_STATE, frappe.get_all(
			"PM Workflow Document State", filters={"parent": self.wf}, pluck="state"))

	def test_without_the_foreign_approver_role_the_site_keeps_one_approval(self):
		original = ag.po_foreign_roles
		ag.po_foreign_roles = lambda: None
		try:
			self.assertEqual(ag.apply_po_foreign_two_step(enable=True), 0)
		finally:
			ag.po_foreign_roles = original

	def _add_steel_force_rows(self):
		"""The hand-added rows Steel Force carries at Pending before this flow: the assistant approves a
		foreign order to Approved, the PO approver a local one, and both hand a Finance order over."""
		fin = ag.PO_FINANCE_STATE
		if not frappe.db.exists("Role", "Finance Manager"):
			frappe.get_doc({"doctype": "Role", "role_name": "Finance Manager"}).insert(ignore_permissions=True)
		if not frappe.db.exists("PM Workflow Document State", {"parent": self.wf, "state": fin}):
			ag._ensure_state_master(fin)
			ag._append_row(self.wf, "PM Workflow Document State", "states", ag._st(fin, "0", "Finance Manager"))
		rule, no_rule = ag.PO_FINANCE_RULE, ag.PO_NO_FINANCE_RULE
		# sf_trading's finance rules close the generated plain approval to an order that goes to Finance
		for name, cond in frappe.get_all(
				"PM Workflow Transition",
				filters={"parent": self.wf, "state": "Pending", "action": "Approve", "next_state": "Approved",
				         "allowed": self.approver, "is_generated": 1},
				fields=["name", "condition"], as_list=True):
			frappe.db.set_value("PM Workflow Transition", name, "condition",
			                    "(%s) and %s" % (cond, no_rule) if cond else no_rule, update_modified=False)
		for action, nxt, role, cond in (
			("Approve", "Approved", self.first, "(%s) and ((%s) and %s)" % (ag.PO_NO_GROUP, ag.PO_FOREIGN, no_rule)),
			("Reject", "Rejected", self.first, "(%s) and (%s)" % (ag.PO_NO_GROUP, ag.PO_FOREIGN)),
			("Approve", "Approved", self.approver, "(%s) and ((%s) and %s)" % (ag.PO_NO_GROUP, ag.PO_LOCAL, no_rule)),
			("Reject", "Rejected", self.approver, "(%s) and (%s)" % (ag.PO_NO_GROUP, ag.PO_LOCAL)),
			("Approve", fin, self.approver, "(%s) and %s" % (ag.PO_NO_GROUP, rule)),
			("Approve", fin, self.first, "(%s) and ((%s) and %s)" % (ag.PO_NO_GROUP, ag.PO_FOREIGN, rule)),
			("Approve", fin, self.approver, "(%s) and ((%s) and %s)" % (ag.PO_NO_GROUP, ag.PO_LOCAL, rule)),
		):
			ag._append_row(self.wf, "PM Workflow Transition", "transitions",
			               ag._hand_row("Pending", action, nxt, role, cond=cond))

	def test_steel_forces_hand_added_rows_become_the_two_step_flow(self):
		self._add_steel_force_rows()
		first_rows = lambda: [r for r in self._rows() if r.state == "Pending" and r.allowed == self.first]
		before = len(first_rows())
		self.assertTrue(ag.po_has_foreign_route(self.wf))
		ag.apply_po_foreign_two_step(enable=True)
		foreign = self._foreign()
		# no assistant row was added or lost: the existing ones were pointed at the second state
		self.assertEqual(len(first_rows()), before)
		self.assertEqual(self._decide("Pending", "Approve", foreign), {(self.first, ag.PO_SECOND_STATE)})
		self.assertEqual(self._decide("Pending", "Approve", foreign, custom_finance_rule="R"),
		                 {(self.first, ag.PO_SECOND_STATE)})
		self.assertEqual(self._decide(ag.PO_SECOND_STATE, "Approve", foreign), {(self.second, "Approved")})
		self.assertEqual(self._decide(ag.PO_SECOND_STATE, "Approve", foreign, custom_finance_rule="R"),
		                 {(self.second, ag.PO_FINANCE_STATE)})
		# a local order is as before: the PO approver alone, to Approved or to Finance
		self.assertEqual(self._decide("Pending", "Approve"), {(self.approver, "Approved")})
		self.assertEqual(self._decide("Pending", "Approve", custom_finance_rule="R"),
		                 {(self.approver, ag.PO_FINANCE_STATE)})
		self.assertEqual({a[0] for a in self._decide("Pending", "Reject", foreign)}, {self.first})

	def test_the_flow_survives_a_rebuild(self):
		ag.apply_po_foreign_two_step(enable=True)
		# a rebuild writes its carried-over rows to the Error Log, which is not rolled back with the rest
		with patch.object(ag.frappe, "log_error"):
			ag._build_po(ag._load_groups())
		foreign = self._foreign()
		self.assertEqual(self._decide("Pending", "Approve", foreign), {(self.first, ag.PO_SECOND_STATE)})
		self.assertEqual(self._decide(ag.PO_SECOND_STATE, "Approve", foreign), {(self.second, "Approved")})
		# the rebuild names the plain approver itself (PO Approver where the role exists)
		self.assertIn((ag.po_approver_role(), "Approved"), self._decide("Pending", "Approve"))
		self.assertFalse([a for a in self._decide("Pending", "Approve", foreign) if a[0] != self.first])
		self.assertEqual(ag.apply_po_foreign_two_step(), 0)
