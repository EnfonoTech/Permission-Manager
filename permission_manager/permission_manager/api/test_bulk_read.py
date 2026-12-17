# permission_manager/permission_manager/api/test_bulk_read.py
"""The approvals page loads however many documents are waiting.

What went wrong on a live site (Steel Force, 17 December 2026): an item import raised 5,284 requests,
every open action's name went into one query, Frappe refused it ("Maximum number of tokens exceeded
(10000)") and My Approvals stopped loading for every user, not only the approver of those requests.
"""

from unittest import TestCase, mock

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import now

from permission_manager.permission_manager.api import approvals
from permission_manager.permission_manager.api.bulk_read import BATCH, batches, get_all_in


class TestBatches(TestCase):
    def test_every_value_once_and_no_batch_too_long(self):
        names = ["N-%05d" % i for i in range(BATCH * 2 + 1)]
        got = batches(names + names[:10] + [None, ""])
        self.assertEqual([len(b) for b in got], [BATCH, BATCH, 1])
        self.assertEqual([n for b in got for n in b], names)

    def test_no_values_reads_nothing(self):
        with mock.patch.object(frappe, "get_all") as get_all:
            self.assertEqual(get_all_in("ToDo", []), [])
            self.assertEqual(get_all_in("ToDo", None), [])
        get_all.assert_not_called()

    def test_the_other_filters_go_with_every_batch(self):
        filters = {"approver_type": "Role"}
        with mock.patch.object(frappe, "get_all", side_effect=lambda dt, filters, **k: [filters]) as get_all:
            rows = get_all_in("ToDo", map(str, range(1, BATCH + 2)), in_field="parent", filters=filters,
                              fields=["name"])
        self.assertEqual(get_all.call_count, 2)
        self.assertTrue(all(r["approver_type"] == "Role" and r["parent"][0] == "in" for r in rows))
        self.assertEqual(filters, {"approver_type": "Role"})


class TestCompaniesHook(TestCase):
    def test_the_app_that_answers_is_never_given_a_long_list(self):
        sizes = []

        def resolver(doctype, names):
            sizes.append(len(names))
            return {n: ["Co " + n] for n in names}

        facts = {("Thing", "T%d" % i): frappe._dict(company="") for i in range(1, BATCH + 2)}
        with mock.patch.object(frappe, "get_hooks", return_value=["x"]), \
             mock.patch.object(frappe, "get_attr", return_value=resolver):
            companies = approvals._document_companies(facts)
        self.assertEqual(sorted(sizes), [1, BATCH])
        self.assertEqual(companies[("Thing", "T1")], ["Co T1"])
        self.assertEqual(companies[("Thing", "T%d" % (BATCH + 1))], ["Co T%d" % (BATCH + 1)])


class TestManyOpenActions(FrappeTestCase):
    """More open actions than one query may name."""

    COUNT = 5200

    def setUp(self):
        stamp = now()
        self.prefix = "_TBULK-" + frappe.generate_hash(length=6)
        rows = [("%s-%05d" % (self.prefix, i), stamp, stamp, "Administrator", "Administrator", 0, "Open",
                 "User", "Administrator", "Pending") for i in range(self.COUNT)]
        frappe.db.bulk_insert(
            "PM Workflow Action",
            ["name", "creation", "modified", "owner", "modified_by", "docstatus", "status",
             "reference_doctype", "reference_name", "workflow_state"], rows)

    def tearDown(self):
        frappe.set_user("Administrator")
        frappe.db.delete("PM Workflow Action", {"name": ["like", self.prefix + "%"]})

    def test_the_page_loads_for_somebody_they_do_not_wait_on(self):
        frappe.set_user("Guest")
        page = approvals.get_my_pending_approvals()
        listed = [i["name"] for g in page["groups"] for i in g["items"]]
        self.assertFalse([n for n in listed if n.startswith(self.prefix)])
