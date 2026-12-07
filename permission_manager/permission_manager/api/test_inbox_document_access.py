# permission_manager/permission_manager/api/test_inbox_document_access.py
"""My Approvals lists a role's rows only for documents the user may open.

What went wrong on a live site (Steel Force, December 2026): the approval workflows were made
common to every company, and a role is site-wide. A Bahrain Customer Approver then found an
OMAN customer waiting in her inbox, and Oman counter-sale users found Bahrain vouchers there, none
of which they could open (applying an action reads the document first, and that read is refused
by their Company / Branch User Permissions). The inbox matched on the role alone.

Mock-based on purpose: the rule is about which rows are kept, not about the database, so these
run the same on a bench and on a laptop.
"""

from contextlib import contextmanager
from datetime import datetime
from unittest import TestCase, mock

import frappe

from permission_manager.permission_manager.api import approvals, approver_away

NOW = datetime(2026, 12, 2, 12, 0, 0)

# name -> (doctype, document, approver_type, approver, assigned_to)
ACTIONS = {
    "ACT-ROLE-BH": ("Customer", "BH-CUSTOMER", "Role", "Customer Approver", None),
    "ACT-ROLE-OM": ("Customer", "OM-CUSTOMER", "Role", "Customer Approver", None),
    "ACT-ROLE-VOUCHER": ("Sales Invoice", "BH-INVOICE", "Role", "Customer Approver", None),
    "ACT-PINNED-OM": ("Customer", "OM-PINNED", "User", "fathima@x.com", "fathima@x.com"),
}


def _action(name):
    doctype, docname, _kind, _approver, assigned_to = ACTIONS[name]
    return frappe._dict(
        name=name, reference_doctype=doctype, reference_name=docname, status="Open",
        workflow_state="Pending Approval", assigned_to=assigned_to, for_submitter=None,
        creation=NOW, priority="Medium", is_adhoc=0, adhoc_for=None, return_to_originator=0,
        completed_by=None,
    )


def _get_all(doctype, filters=None, fields=None, pluck=None, **kwargs):
    if doctype == "PM Workflow Action":
        return [_action(n) for n in ACTIONS]
    if doctype == "PM Workflow Action Permitted Role":
        parents = (filters or {}).get("parent", [None, []])[1]
        return [frappe._dict(parent=n, approver_type=ACTIONS[n][2], approver=ACTIONS[n][3])
                for n in parents if n in ACTIONS]
    if doctype == "PM Workflow":
        return [frappe._dict(name="WF-" + dt, document_type=dt) for dt in _DOCTYPES]
    if doctype == "PM Workflow Transition":
        # a row with nothing to press is not listed, so the fixtures say what can be pressed
        return [
            frappe._dict(
                parent="WF-" + dt, idx=1, state="Pending Approval", action=action, next_state=nxt,
                allowed="Customer Approver", approver_type="Role", use_approver_matrix=0,
                matrix_fallback_role=None, allow_self_approval=1, require_attachment=0,
                require_comment=0, is_return_for_correction=0, condition=None,
            )
            for dt in _DOCTYPES for action, nxt in (("Approve", "Approved"), ("Reject", "Rejected"))
        ]
    return []


_DOCTYPES = ("Customer", "Sales Invoice")


@contextmanager
def inbox(user, roles, openable, get_list_error=None, readable=None):
    """The inbox as `user`, holding `roles`, who may open only the `openable` documents.
    `readable` is what the document-level check answers, where it differs from the list query."""
    asked = {}
    readable = openable if readable is None else readable

    def get_list(doctype, filters=None, pluck=None, limit_page_length=None, **kwargs):
        asked[doctype] = list(filters["name"][1])
        if get_list_error and doctype in get_list_error:
            raise get_list_error[doctype]
        return [n for n in filters["name"][1] if (doctype, n) in openable]

    with mock.patch.object(frappe, "session", frappe._dict(user=user)), \
         mock.patch.object(frappe, "get_roles", return_value=list(roles)), \
         mock.patch.object(frappe, "get_all", side_effect=_get_all), \
         mock.patch.object(frappe, "get_list", side_effect=get_list), \
         mock.patch.object(frappe, "clear_last_message", create=True), \
         mock.patch.object(frappe, "db", mock.MagicMock(**{
             "table_exists.return_value": True, "get_value.return_value": None,
             "has_column.return_value": False})), \
         mock.patch.object(approvals, "_may_read",
                           side_effect=lambda dt, dn, user=None: (dt, dn) in readable), \
         mock.patch.object(approvals, "_doc_facts", return_value={}), \
         mock.patch.object(approvals, "_full_names", return_value={}), \
         mock.patch.object(approvals, "_condition_check", return_value=lambda t: True), \
         mock.patch.object(approvals, "sent_back_states", return_value={}), \
         mock.patch.object(approver_away, "delegated_roles", return_value={}), \
         mock.patch.object(frappe.utils, "format_datetime", return_value="", create=True), \
         mock.patch.object(approvals, "_hidden_doctypes", return_value=[]), \
         mock.patch.object(approvals, "_only_pending_docs", side_effect=lambda a: a), \
         mock.patch.object(approvals, "_returns_among", return_value=set()), \
         mock.patch.object(approvals, "now_datetime", return_value=NOW):
        yield asked


def payload_for(user, roles, openable, get_list_error=None, readable=None):
    with inbox(user, roles, openable, get_list_error, readable) as asked:
        return approvals._pm_pending_approvals(), asked


def rows_for(user, roles, openable, get_list_error=None, readable=None):
    payload, asked = payload_for(user, roles, openable, get_list_error, readable)
    return sorted(r["docname"] for g in payload["groups"] for r in g["items"]), asked


class TestInboxHoldsRoleRowsToOpenableDocuments(TestCase):
    ROLES = ["Customer Approver", "Desk User"]

    def test_a_bahrain_approver_does_not_see_an_oman_customer(self):
        # she may open the Bahrain customer and the invoice, not the Oman customer
        shown, _ = rows_for("fathima@x.com", self.ROLES,
                            {("Customer", "BH-CUSTOMER"), ("Sales Invoice", "BH-INVOICE"),
                             ("Customer", "OM-PINNED")})
        self.assertIn("BH-CUSTOMER", shown)
        self.assertNotIn("OM-CUSTOMER", shown)

    def test_an_unrelated_voucher_is_hidden_as_well(self):
        # an Oman counter-sale user who happens to hold the role: Bahrain's customer and invoice
        # are not theirs, and the row pinned to Fathima was never theirs at all
        shown, _ = rows_for("om.counter@x.com", self.ROLES,
                            {("Customer", "OM-CUSTOMER")})
        self.assertEqual(shown, ["OM-CUSTOMER"])

    def test_a_role_routed_row_stays_when_the_user_can_open_it(self):
        shown, _ = rows_for("fathima@x.com", self.ROLES,
                            {("Customer", "BH-CUSTOMER"), ("Customer", "OM-CUSTOMER"),
                             ("Sales Invoice", "BH-INVOICE")})
        self.assertIn("OM-CUSTOMER", shown)    # nothing keeps this user off it: not our call to hide it

    def test_a_row_pinned_to_the_user_is_never_dropped(self):
        # the approver matrix / a reassignment named this person: unreadable, it is not listed as
        # waiting, but it stays on the page, saying only which document it is
        payload, _ = payload_for("fathima@x.com", self.ROLES, set())
        self.assertEqual(payload["groups"], [])
        self.assertEqual([(r["docname"], r["bucket"], r["available_actions"]) for r in payload["others"]],
                         [("OM-PINNED", "no_access", [])])

    def test_administrator_is_not_held_to_anything(self):
        shown, asked = rows_for("Administrator", ["Administrator"], set())
        self.assertEqual(shown, sorted(n[1] for n in ACTIONS.values()))
        self.assertEqual(asked, {})

    def test_one_query_per_doctype_not_one_per_row(self):
        _, asked = rows_for("fathima@x.com", self.ROLES, set())
        self.assertEqual(sorted(asked), ["Customer", "Sales Invoice"])
        self.assertEqual(sorted(asked["Customer"]), ["BH-CUSTOMER", "OM-CUSTOMER", "OM-PINNED"])

    def test_a_doctype_the_user_cannot_read_at_all_contributes_nothing(self):
        shown, _ = rows_for("fathima@x.com", self.ROLES,
                            {("Customer", "BH-CUSTOMER")},
                            get_list_error={"Sales Invoice": frappe.PermissionError})
        self.assertEqual(shown, ["BH-CUSTOMER"])

    def test_an_unexpected_failure_never_hides_a_pending_approval(self):
        # the list query fails: the document-level check still decides
        shown, _ = rows_for("fathima@x.com", self.ROLES, set(),
                            get_list_error={"Customer": RuntimeError("db hiccup")},
                            readable={("Customer", "BH-CUSTOMER"), ("Customer", "OM-CUSTOMER")})
        self.assertIn("BH-CUSTOMER", shown)
        self.assertIn("OM-CUSTOMER", shown)
        self.assertNotIn("BH-INVOICE", shown)    # Sales Invoice answered normally: nothing openable


class TestDocumentsUserCanOpen(TestCase):
    def test_chunks_long_lists(self):
        calls = []

        def get_list(doctype, filters=None, **kwargs):
            calls.append(len(filters["name"][1]))
            return []

        pairs = [("Customer", "C-%d" % i) for i in range(1201)]
        with mock.patch.object(frappe, "get_list", side_effect=get_list):
            approvals._documents_user_can_open(pairs)
        self.assertEqual(calls, [500, 500, 201])

    def test_ignores_blank_pairs(self):
        with mock.patch.object(frappe, "get_list") as get_list:
            self.assertEqual(approvals._documents_user_can_open([("", "x"), ("Customer", "")]), set())
        get_list.assert_not_called()
