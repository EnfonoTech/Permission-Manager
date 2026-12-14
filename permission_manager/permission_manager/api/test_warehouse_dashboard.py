# permission_manager/permission_manager/api/test_warehouse_dashboard.py
"""Warehouse Dashboard covers every warehouse a user is permitted, not only the default one.

A store keeper with two Warehouse User Permissions saw only the default one, so the warehouse
chips on the dashboard had nothing to switch to.
"""

import frappe
from frappe.tests.utils import FrappeTestCase

from permission_manager.permission_manager.api.warehouse_dashboard import (
	_user_warehouses,
	get_warehouse_dashboard_data,
)

USER = "_test_pm_wh_dash@example.com"


def _company():
	return frappe.db.get_value("Company", {}, "name")


def _warehouse(name, company):
	full = "%s - %s" % (name, frappe.db.get_value("Company", company, "abbr"))
	if not frappe.db.exists("Warehouse", full):
		frappe.get_doc({"doctype": "Warehouse", "warehouse_name": name, "company": company,
		                "is_group": 0}).insert(ignore_permissions=True)
	return full


def _permit(warehouse, is_default=0, applicable_for=None):
	doc = frappe.get_doc({
		"doctype": "User Permission", "user": USER, "allow": "Warehouse", "for_value": warehouse,
		"is_default": is_default,
		"apply_to_all_doctypes": 0 if applicable_for else 1,
		"applicable_for": applicable_for,
	})
	doc.insert(ignore_permissions=True)
	return doc


class TestWarehouseDashboard(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		company = _company()
		cls.wh_a = _warehouse("_Test PM Dash A", company)
		cls.wh_b = _warehouse("_Test PM Dash B", company)
		if not frappe.db.exists("User", USER):
			frappe.get_doc({"doctype": "User", "email": USER, "first_name": "PM Dash",
			                "send_welcome_email": 0}).insert(ignore_permissions=True)

	def setUp(self):
		# undo each test to here, not the whole transaction: a full rollback also took the user
		# and warehouses setUpClass made, and every later test failed on "Could not find User"
		frappe.db.savepoint("pm_wh_dash")
		frappe.db.delete("User Permission", {"user": USER})

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback(save_point="pm_wh_dash")

	def test_lists_every_permitted_warehouse_default_first(self):
		_permit(self.wh_b, is_default=1)
		_permit(self.wh_a)
		warehouses, defaults = _user_warehouses(USER)
		self.assertEqual(warehouses, [self.wh_b, self.wh_a])
		self.assertEqual(defaults, [self.wh_b])

	def test_no_default_still_lists_warehouses(self):
		_permit(self.wh_a)
		_permit(self.wh_b)
		warehouses, defaults = _user_warehouses(USER)
		self.assertEqual(sorted(warehouses), sorted([self.wh_a, self.wh_b]))
		self.assertEqual(defaults, [])

	def test_warehouse_permitted_twice_is_listed_once(self):
		_permit(self.wh_a, is_default=1, applicable_for="Material Request")
		_permit(self.wh_a, applicable_for="Stock Entry")
		warehouses, defaults = _user_warehouses(USER)
		self.assertEqual(warehouses, [self.wh_a])
		self.assertEqual(defaults, [self.wh_a])

	def test_dashboard_payload_carries_all_warehouses(self):
		_permit(self.wh_a, is_default=1)
		_permit(self.wh_b)
		frappe.set_user(USER)
		data = get_warehouse_dashboard_data()
		self.assertEqual(data["warehouses"], [self.wh_a, self.wh_b])
		self.assertEqual(data["default_warehouses"], [self.wh_a])
