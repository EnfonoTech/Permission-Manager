# permission_manager/permission_manager/api/test_po_service_group.py
"""A Purchase Order for a service goes to the chain of the group its expense account carries, as its
invoice does; the normal approver's routes at Pending are closed to such an order.

Stamping and generation are tested with the site lookups replaced, so nothing is read or written. The
last class works on the site's own Purchase Order workflow inside a savepoint that is rolled back.
"""

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from permission_manager.permission_manager.api import approval_group as ag

GROUPS = {
	"Asset": {"stages": [{"approver_role": "Department Head"}, {"approver_role": "General Manager"},
	                     {"approver_role": "Accountant"}], "templates": []},
	"Vehicle": {"stages": [{"approver_role": "Vehicle Dept Head"}, {"approver_role": "Accountant"}],
	            "templates": []},
}
TAGS = {"Vehicle Repair - T": "Vehicle", "Ghost Account - T": "Ghost"}


class FakePO(dict):
	"""What stamp_purchase_order reads of a Purchase Order: get / set / the version before this save."""

	def __init__(self, items, before_state=None, group=None, new=False):
		super().__init__(items=items, company="_T", custom_approval_group=group)
		self._before = None if new else frappe._dict(workflow_state=before_state)

	def set(self, key, value):
		self[key] = value

	def get_doc_before_save(self):
		return self._before


def line(account=None, service=True, asset=False):
	return frappe._dict(item_code="X", expense_account=account, is_fixed_asset=int(asset), _service=service)


def stamp(doc):
	with patch.object(ag.frappe.db, "has_column", return_value=True), \
			patch.object(ag, "_has_asset_group", return_value=True), \
			patch.object(ag, "_is_service_line", lambda item: bool(item.get("_service")) and not item.get("is_fixed_asset")), \
			patch.object(ag, "_line_expense_account", lambda item, company: item.get("expense_account") or ""), \
			patch.object(ag, "account_group", lambda acc: TAGS.get(acc, "")), \
			patch.object(ag, "_load_groups", return_value=GROUPS):
		ag.stamp_purchase_order(doc)
	return doc.get("custom_approval_group")


class TestStampPurchaseOrder(FrappeTestCase):
	def test_service_line_takes_its_accounts_group(self):
		self.assertEqual(stamp(FakePO([line("Vehicle Repair - T")], "Draft")), "Vehicle")

	def test_stock_line_is_not_routed_by_its_account(self):
		self.assertEqual(stamp(FakePO([line("Vehicle Repair - T", service=False)], "Draft")), "")

	def test_fixed_asset_wins_over_a_service_line(self):
		doc = FakePO([line("Vehicle Repair - T"), line(asset=True)], "Draft")
		self.assertEqual(stamp(doc), "Asset")

	def test_first_tagged_service_line_decides(self):
		doc = FakePO([line("Untagged - T"), line("Vehicle Repair - T", service=False),
		              line("Vehicle Repair - T")], "Draft")
		self.assertEqual(stamp(doc), "Vehicle")

	def test_group_without_a_chain_keeps_the_normal_flow(self):
		self.assertEqual(stamp(FakePO([line("Ghost Account - T")], "Draft")), "")

	def test_untagged_order_keeps_the_normal_flow(self):
		self.assertEqual(stamp(FakePO([line("Untagged - T")], "Draft", group="Vehicle")), "")

	def test_new_and_rejected_orders_are_stamped(self):
		self.assertEqual(stamp(FakePO([line("Vehicle Repair - T")], new=True)), "Vehicle")
		self.assertEqual(stamp(FakePO([line("Vehicle Repair - T")], "Rejected")), "Vehicle")

	def test_order_waiting_in_a_chain_keeps_its_group(self):
		# an approver's edit or a re-tagged account must not move it off the state it waits in
		self.assertEqual(stamp(FakePO([line("Vehicle Repair - T")], "Pending", group="")), "")
		self.assertEqual(stamp(FakePO([line("Untagged - T")], "Pending Accounts", group="Vehicle")), "Vehicle")


class TestServiceLine(FrappeTestCase):
	def _is_service(self, item, master):
		with patch.object(ag.frappe, "get_cached_value", return_value=master):
			return ag._is_service_line(item)

	def test_non_stock_item_is_a_service_line(self):
		self.assertTrue(self._is_service(frappe._dict(item_code="S"), {"is_stock_item": 0}))

	def test_stock_item_is_not(self):
		self.assertFalse(self._is_service(frappe._dict(item_code="S"), {"is_stock_item": 1}))

	def test_fixed_asset_is_not(self):
		self.assertFalse(self._is_service(frappe._dict(item_code="S", is_fixed_asset=1), {"is_stock_item": 0}))

	def test_unknown_or_missing_item_is_not(self):
		self.assertFalse(self._is_service(frappe._dict(item_code="S"), None))
		self.assertFalse(self._is_service(frappe._dict(item_code=None), {"is_stock_item": 0}))


class TestLineExpenseAccount(FrappeTestCase):
	def _account(self, item, item_default=None, group_default=None, company_default=None):
		with patch("erpnext.stock.doctype.item.item.get_item_defaults",
		           return_value={"expense_account": item_default}), \
				patch("erpnext.setup.doctype.item_group.item_group.get_item_group_defaults",
				      return_value={"expense_account": group_default}), \
				patch.object(ag.frappe, "get_cached_value", return_value=company_default):
			return ag._line_expense_account(item, "_T")

	def test_the_lines_own_account_wins(self):
		self.assertEqual(self._account(frappe._dict(item_code="S", expense_account="Row - T"), "Item - T"), "Row - T")

	def test_blank_line_falls_back_item_then_group_then_company(self):
		blank = frappe._dict(item_code="S", expense_account=None)
		self.assertEqual(self._account(blank, "Item - T", "Group - T", "Co - T"), "Item - T")
		self.assertEqual(self._account(blank, None, "Group - T", "Co - T"), "Group - T")
		self.assertEqual(self._account(blank, None, None, "Co - T"), "Co - T")
		self.assertEqual(self._account(blank), "")


def _generate(groups):
	seen = {}

	def record(document_type, workflow_name, states, transitions):
		seen["states"], seen["transitions"] = states, transitions

	with patch.object(ag.frappe.db, "exists", return_value=True), patch.object(ag, "_build", record), \
			patch.object(ag, "guard_po_plain_routes", return_value=0), \
			patch.object(ag, "apply_po_foreign_two_step", return_value=0):
		ag._build_po(groups)
	return seen["states"], seen["transitions"]


class TestPOWorkflowGeneration(FrappeTestCase):
	def test_every_group_gets_its_chain(self):
		_, tx = _generate(GROUPS)
		vehicle = [(t["state"], t["action"], t["next_state"], t["allowed"]) for t in tx
		           if t.get("condition") == "doc.custom_approval_group == 'Vehicle'"]
		self.assertIn(("Pending", "Approve", "Pending Accounts", "Vehicle Dept Head"), vehicle)
		self.assertIn(("Pending Accounts", "Approve", "Approved", "Accountant"), vehicle)
		self.assertIn(("Pending", "Reject", "Rejected", "Vehicle Dept Head"), vehicle)
		asset = [t for t in tx if t.get("condition") == "doc.custom_approval_group == 'Asset'"]
		self.assertEqual(len(asset), 6)

	def test_normal_approver_is_closed_to_group_orders(self):
		_, tx = _generate(GROUPS)
		plain = [t for t in tx if t["state"] == "Pending" and t["allowed"] == "PO Approver"]
		self.assertEqual(len(plain), 2)
		self.assertTrue(all(t["condition"] == ag.PO_NO_GROUP for t in plain))

	def test_chain_states_exist(self):
		states, _ = _generate(GROUPS)
		names = [s["state"] for s in states]
		self.assertIn("Pending Accounts", names)
		self.assertIn("Pending L3", names)
		self.assertEqual(len(names), len(set(names)))

	def test_no_groups_no_chain_states(self):
		states, tx = _generate({})
		self.assertNotIn("Pending Accounts", [s["state"] for s in states])
		self.assertFalse([t for t in tx if "==" in (t.get("condition") or "")])


class TestGuardedCondition(FrappeTestCase):
	def test_empty_condition_becomes_the_guard(self):
		self.assertEqual(ag.po_guarded_condition(None), ag.PO_NO_GROUP)
		self.assertEqual(ag.po_guarded_condition("  "), ag.PO_NO_GROUP)

	def test_plain_condition_is_wrapped(self):
		cond = "doc.currency == 'BHD' and not doc.get(\"custom_finance_rule\")"
		self.assertEqual(ag.po_guarded_condition(cond), "(%s) and (%s)" % (ag.PO_NO_GROUP, cond))

	def test_group_aware_condition_is_left(self):
		for cond in ("doc.custom_approval_group == 'Asset'", ag.PO_NO_GROUP,
		             "(not doc.custom_approval_group) and doc.get(\"custom_finance_rule\")"):
			self.assertEqual(ag.po_guarded_condition(cond), cond)

	def test_idempotent(self):
		once = ag.po_guarded_condition("doc.currency != 'USD'")
		self.assertEqual(ag.po_guarded_condition(once), once)


class TestInPlaceOnTheSite(FrappeTestCase):
	"""add_po_group_routes + guard_po_plain_routes on this site's Purchase Order workflow, rolled back."""

	def setUp(self):
		self.wf = ag._common_workflow("Purchase Order", ag.PO_WORKFLOW)
		self.groups = ag._load_groups()
		if not self.wf or not self.groups:
			self.skipTest("no Purchase Order workflow or no approval group on this site")
		frappe.db.savepoint("po_service_group")

	def tearDown(self):
		frappe.db.rollback(save_point="po_service_group")
		frappe.clear_document_cache("PM Workflow", self.wf)

	def _rows(self):
		return frappe.get_all("PM Workflow Transition", filters={"parent": self.wf, "parenttype": "PM Workflow"},
		                      fields=["state", "action", "next_state", "allowed", "condition"])

	def test_chains_added_once_and_pending_closed(self):
		ag.add_po_group_routes()
		self.assertEqual(ag.add_po_group_routes(), 0)
		ag.guard_po_plain_routes()
		self.assertEqual(ag.guard_po_plain_routes(), 0)
		rows = self._rows()
		for g, cfg in self.groups.items():
			first = cfg["stages"][0]["approver_role"]
			self.assertTrue(any(r.state == "Pending" and r.action == "Approve" and r.allowed == first
			                    and r.condition == "doc.custom_approval_group == %r" % g for r in rows), g)
		self.assertTrue(all(ag.FIELD in (r.condition or "") for r in rows if r.state == "Pending"))
		states = set(frappe.get_all("PM Workflow Document State",
		                            filters={"parent": self.wf, "parenttype": "PM Workflow"}, pluck="state"))
		self.assertTrue({r.state for r in rows} | {r.next_state for r in rows} <= states)
