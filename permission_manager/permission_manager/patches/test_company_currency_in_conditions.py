# permission_manager/permission_manager/patches/test_company_currency_in_conditions.py
"""A hand-added route that compares the document's currency with a literal compares it with the company's.

    bench --site <scratch-site> run-tests --module permission_manager.permission_manager.patches.test_company_currency_in_conditions
"""

import frappe
from frappe.tests.utils import FrappeTestCase

from permission_manager.permission_manager.api.approval_group import COMPANY_CURRENCY_EXPR
from permission_manager.permission_manager.patches import company_currency_in_conditions as patch

X = COMPANY_CURRENCY_EXPR


class TestCompanyCurrencyCondition(FrappeTestCase):
	def test_the_six_purchase_order_conditions_found_on_steel_force(self):
		for old, new in (
			("doc.currency != 'BHD'", "doc.currency != " + X),
			("doc.currency == 'BHD'", "doc.currency == " + X),
			("(doc.currency != 'BHD') and not doc.get(\"custom_finance_rule\")",
				"(doc.currency != " + X + ") and not doc.get(\"custom_finance_rule\")"),
			("(doc.currency == 'BHD') and not doc.get(\"custom_finance_rule\")",
				"(doc.currency == " + X + ") and not doc.get(\"custom_finance_rule\")"),
			("(doc.currency == 'BHD') and doc.get(\"custom_finance_rule\")",
				"(doc.currency == " + X + ") and doc.get(\"custom_finance_rule\")"),
			("(doc.currency != 'BHD') and doc.get(\"custom_finance_rule\")",
				"(doc.currency != " + X + ") and doc.get(\"custom_finance_rule\")"),
		):
			self.assertEqual(patch.company_currency_condition(old, "BHD"), new)

	def test_every_comparison_in_one_condition(self):
		self.assertEqual(
			patch.company_currency_condition("doc.currency == 'BHD' or doc.currency != 'BHD'", "BHD"),
			"doc.currency == %s or doc.currency != %s" % (X, X),
		)

	def test_double_quotes_spacing_and_case(self):
		self.assertEqual(patch.company_currency_condition('doc.currency=="BHD"', "BHD"), "doc.currency==" + X)
		self.assertEqual(patch.company_currency_condition("doc.currency  !=  'bhd'", "BHD"), "doc.currency  !=  " + X)

	def test_another_currency_named_on_purpose_stays(self):
		cond = "doc.currency == 'USD' and doc.grand_total > 5000"
		self.assertEqual(patch.company_currency_condition(cond, "BHD"), cond)

	def test_conditions_with_no_comparison_are_not_touched(self):
		for cond in ("doc.is_return", "not doc.custom_approval_group", "doc.grand_total > 100", "", None):
			self.assertEqual(patch.company_currency_condition(cond, "BHD"), cond)

	def test_a_rewritten_condition_is_not_rewritten_again(self):
		once = patch.company_currency_condition("doc.currency == 'BHD'", "BHD")
		self.assertEqual(patch.company_currency_condition(once, "BHD"), once)

	def test_no_default_currency_means_nothing_to_rewrite(self):
		self.assertEqual(patch.company_currency_condition("doc.currency == 'BHD'", None), "doc.currency == 'BHD'")


class TestExecute(FrappeTestCase):
	"""Against a real row; FrappeTestCase rolls back."""

	def setUp(self):
		company = frappe.db.get_single_value("Global Defaults", "default_company")
		self.literal = company and frappe.db.get_value("Company", company, "default_currency")
		parent = frappe.db.get_value("PM Workflow", {}, "name")
		if not (self.literal and parent):
			self.skipTest("needs a default company and one PM Workflow")
		self.parent = parent

	def _add(self, condition):
		row = frappe.get_doc({"doctype": "PM Workflow Transition", "parent": self.parent, "parenttype": "PM Workflow",
			"parentfield": "transitions", "idx": 9999, "state": "Pending", "action": "Approve", "next_state": "Approved",
			"approver_type": "Role", "allowed": "System Manager", "condition": condition})
		row.db_insert()
		return row.name

	def _condition(self, name):
		return frappe.db.get_value("PM Workflow Transition", name, "condition")

	def test_rewrites_the_literal_of_the_default_company_and_leaves_the_rest(self):
		literal_row = self._add("doc.currency == '%s' and not doc.is_return" % self.literal)
		other_row = self._add("doc.currency == 'ZZZ'")
		plain_row = self._add("doc.is_return")
		patch.execute()
		self.assertEqual(self._condition(literal_row), "doc.currency == %s and not doc.is_return" % X)
		self.assertEqual(self._condition(other_row), "doc.currency == 'ZZZ'")
		self.assertEqual(self._condition(plain_row), "doc.is_return")

	def test_a_second_run_changes_nothing(self):
		row = self._add("doc.currency != '%s'" % self.literal)
		patch.execute()
		first = self._condition(row)
		patch.execute()
		self.assertEqual(self._condition(row), first)
