# permission_manager/permission_manager/api/test_cancelled_links.py
"""A document that links to a cancelled one says so on the approvals page.

What went wrong on a live site (Steel Force, December 2026): a Material Request was cancelled after
a Purchase Order was raised from it. The order sat in My Approvals looking like any other, and the
approver learnt of it from "Cannot link cancelled document" after pressing Approve.

Driven through a real PM Workflow on throwaway doctypes. They are never created by the tests --
this app is shared by client sites. On a test site, create them once:

    bench --site <test-site> execute \
        permission_manager.permission_manager.api.test_cancelled_links.setup_fixture

Without them every test here is skipped.
"""

import frappe
from frappe.tests.utils import FrappeTestCase

from permission_manager.permission_manager.api.test_inbox_gaps import (
    R_APPR,
    R_INIT,
    U_A,
    U_INIT,
    setup_e2e_fixture,
)

SRC = "PM CL Source"
LINE = "PM CL Line"
ORDER = "PM CL Order"
WF = "_Test PM CL Flow"


def setup_fixture():
    """A request, an order raised from it, and a one-step approval. For a test site only."""
    setup_e2e_fixture()

    def doctype(name, fields, **extra):
        if frappe.db.exists("DocType", name):
            return
        spec = {"doctype": "DocType", "name": name, "module": "Permission Manager", "custom": 1,
                "fields": fields}
        spec.update(extra)
        frappe.get_doc(spec).insert(ignore_permissions=True)

    def perms():
        both = {"read": 1, "write": 1, "create": 1, "submit": 1}
        return [dict(both, role="System Manager", cancel=1, delete=1),
                dict(both, role=R_INIT), dict(both, role=R_APPR)]

    def link(fieldname, options, fieldtype="Link"):
        return {"fieldname": fieldname, "fieldtype": fieldtype, "label": fieldname.title(),
                "options": options}

    doctype(SRC, [{"fieldname": "title_text", "fieldtype": "Data", "label": "Title"}],
            is_submittable=1, autoname="PMCLS-.#####", permissions=perms())
    doctype(LINE, [link("source", SRC), link("ref_type", "DocType"),
                   link("ref_name", "ref_type", "Dynamic Link")], istable=1)
    doctype(ORDER, [
        {"fieldname": "party_name", "fieldtype": "Data", "label": "Party Name"},
        link("source", SRC),
        link("lines", LINE, "Table"),
        dict(link("workflow_state", "Workflow State"), allow_on_submit=1, hidden=1, no_copy=1),
    ], is_submittable=1, autoname="PMCLO-.#####", permissions=perms())

    if not frappe.db.exists("PM Workflow", WF):
        def st(state, doc_status=0):
            return {"state": state, "doc_status": str(doc_status),
                    "is_optional_state": 0, "edit_permission_type": "Role",
                    "allow_edit": "System Manager"}

        def tr(state, action, next_state, role):
            return {"state": state, "action": action, "next_state": next_state,
                    "approver_type": "Role", "allowed": role, "allow_self_approval": 1,
                    "priority": "Medium"}

        frappe.get_doc({
            "doctype": "PM Workflow", "workflow_name": WF, "document_type": ORDER, "is_active": 1,
            "workflow_state_field": "workflow_state",
            "states": [st("Draft"), st("Pending L1"), st("Approved", 1), st("Rejected")],
            "transitions": [
                tr("Draft", "Send for Approval", "Pending L1", R_INIT),
                tr("Pending L1", "Approve", "Approved", R_APPR),
                tr("Pending L1", "Reject", "Rejected", R_APPR),
            ],
        }).insert(ignore_permissions=True)
    frappe.db.commit()


class TestCancelledLinks(FrappeTestCase):
    def setUp(self):
        if not frappe.db.exists("DocType", ORDER):
            self.skipTest("run setup_fixture on a test site first")
        frappe.set_user("Administrator")

    def tearDown(self):
        frappe.set_user("Administrator")

    def request(self):
        doc = frappe.get_doc({"doctype": SRC, "title_text": "req"}).insert(ignore_permissions=True)
        doc.submit()
        return doc

    def order(self, **values):
        from permission_manager.permission_manager.api.approvals import quick_apply_workflow_action

        frappe.set_user(U_INIT)
        doc = frappe.get_doc(dict({"doctype": ORDER, "party_name": "Acme"}, **values)).insert()
        quick_apply_workflow_action(ORDER, doc.name, "Send for Approval")
        frappe.set_user("Administrator")
        return doc.name

    def answer(self, docname, action):
        from permission_manager.permission_manager.api.approvals import quick_apply_workflow_action

        frappe.set_user(U_A)
        try:
            return quick_apply_workflow_action(ORDER, docname, action, "because")
        finally:
            frappe.set_user("Administrator")

    def pending_row(self, docname):
        from permission_manager.permission_manager.api.approvals import get_my_pending_approvals

        frappe.set_user(U_A)
        try:
            data = get_my_pending_approvals()
        finally:
            frappe.set_user("Administrator")
        rows = [r for g in data["groups"] for r in g["items"]] + data["others"]
        return next(r for r in rows if r["docname"] == docname)

    def test_row_names_the_cancelled_request_and_offers_no_bulk_answer(self):
        req = self.request()
        name = self.order(lines=[{"source": req.name}])
        req.cancel()

        row = self.pending_row(name)

        self.assertEqual(row["cancelled_links"], [{"doctype": SRC, "name": req.name}])
        self.assertTrue(row["action_meta"]["Approve"]["cancelled_link"])
        self.assertTrue(row["action_meta"]["Reject"]["cancelled_link"])
        self.assertEqual((row["bulk_approve"], row["bulk_reject"]), ("", ""))
        self.assertEqual(row["bucket"], "decide")

    def test_the_engine_refuses_both_answers(self):
        """Why the buttons are locked: neither one can go through."""
        req = self.request()
        name = self.order(lines=[{"source": req.name}])
        req.cancel()

        for action in ("Approve", "Reject"):
            with self.assertRaises(frappe.CancelledLinkError):
                self.answer(name, action)
            frappe.clear_messages()
        self.assertEqual(frappe.db.get_value(ORDER, name, "workflow_state"), "Pending L1")

    def test_a_link_on_the_document_itself_and_a_dynamic_link_count_too(self):
        a, b = self.request(), self.request()
        name = self.order(source=a.name, lines=[{"ref_type": SRC, "ref_name": b.name}])
        a.cancel()
        b.cancel()

        links = self.pending_row(name)["cancelled_links"]

        self.assertEqual([l["name"] for l in links], sorted([a.name, b.name]))

    def test_a_live_link_is_left_alone(self):
        req = self.request()
        name = self.order(source=req.name, lines=[{"source": req.name}])

        row = self.pending_row(name)

        self.assertEqual(row["cancelled_links"], [])
        self.assertFalse(row["action_meta"]["Approve"]["cancelled_link"])
        self.assertEqual(row["bulk_approve"], "Approve")
        self.answer(name, "Approve")
        self.assertEqual(frappe.db.get_value(ORDER, name, "workflow_state"), "Approved")

    def test_the_author_sees_it_and_is_not_offered_a_reminder(self):
        from permission_manager.permission_manager.api.approval_requests import get_my_requests

        req = self.request()
        name = self.order(lines=[{"source": req.name}])
        req.cancel()

        frappe.set_user(U_INIT)
        row = next(r for r in get_my_requests() if r["docname"] == name)

        self.assertEqual(row["cancelled_links"], [{"doctype": SRC, "name": req.name}])
        self.assertFalse(row["can_remind"])

    def test_a_returned_document_says_so_too(self):
        from permission_manager.permission_manager.api.approvals import get_sent_back_documents

        req = self.request()
        name = self.order(lines=[{"source": req.name}])
        self.answer(name, "Reject")
        req.cancel()

        frappe.set_user(U_INIT)
        row = next(r for r in get_sent_back_documents() if r["docname"] == name)

        self.assertEqual(row["cancelled_links"], [{"doctype": SRC, "name": req.name}])

    def test_a_submitted_document_is_not_flagged(self):
        """Granting a cancellation request does not check links."""
        from permission_manager.permission_manager.api.cancelled_links import cancelled_links_of

        req = self.request()
        name = self.order(lines=[{"source": req.name}])
        self.answer(name, "Approve")
        frappe.db.set_value(SRC, req.name, "docstatus", 2)

        self.assertEqual(cancelled_links_of([(ORDER, name)]), {})
