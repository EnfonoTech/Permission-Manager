# permission_manager/permission_manager/api/test_inbox_gaps.py
"""End to end: the approvals page fixes, driven through a real PM Workflow.

These tests need a small throwaway workflow on a throwaway doctype. They never create it
themselves -- this app is shared by client sites, and running the suite there must not leave a
doctype, roles and users behind. On a test site, create the fixture once:

    bench --site <test-site> execute \
        permission_manager.permission_manager.api.test_inbox_gaps.setup_e2e_fixture

Without it every test here is skipped.

The flow:  Draft --Send for Approval--> Pending L1 --Approve--> Pending L2 --Approve--> Approved
           Pending L1 also offers Query (back to Draft) and Reject; L2 offers Reject.
"""

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, nowdate

DT = "PM Inbox Test Doc"
WF = "_Test PM Inbox Flow"
R_INIT, R_APPR, R_READ = "_Test PM Initiator", "_Test PM Approver", "_Test PM Reader"
U_INIT = "pm-init@example.com"
U_A = "pm-appr-a@example.com"
U_B = "pm-appr-b@example.com"
U_COVER = "pm-cover@example.com"
U_SELF = "pm-self@example.com"
U_OUT = "pm-outsider@example.com"

USERS = {
    U_INIT: ("Ina", [R_INIT]),
    U_A: ("Abe", [R_APPR]),
    U_B: ("Bea", [R_APPR]),
    U_COVER: ("Cleo", [R_READ]),
    U_SELF: ("Sam", [R_INIT, R_APPR]),
    U_OUT: ("Otto", []),
}


def setup_e2e_fixture():
    """Create the throwaway doctype, roles, users and workflow. For a test site only."""
    for role in (R_INIT, R_APPR, R_READ):
        if not frappe.db.exists("Role", role):
            frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1}).insert(ignore_permissions=True)

    for state in ("Draft", "Pending L1", "Pending L2", "Approved", "Rejected"):
        if not frappe.db.exists("Workflow State", state):
            frappe.get_doc({"doctype": "Workflow State", "workflow_state_name": state}).insert(ignore_permissions=True)
    for action in ("Send for Approval", "Approve", "Query", "Reject"):
        if not frappe.db.exists("Workflow Action Master", action):
            frappe.get_doc({"doctype": "Workflow Action Master", "workflow_action_name": action}).insert(
                ignore_permissions=True)

    if not frappe.db.exists("DocType", DT):
        perm = lambda role, **kw: dict({"role": role, "read": 1}, **kw)  # noqa: E731
        frappe.get_doc({
            "doctype": "DocType",
            "name": DT,
            "module": "Permission Manager",
            "custom": 1,
            "is_submittable": 1,
            "autoname": "PMIT-.#####",
            "fields": [
                {"fieldname": "party_name", "fieldtype": "Data", "label": "Party Name", "in_list_view": 1},
                {"fieldname": "grand_total", "fieldtype": "Currency", "label": "Grand Total", "in_list_view": 1},
                {"fieldname": "remarks", "fieldtype": "Small Text", "label": "Remarks"},
                {"fieldname": "workflow_state", "fieldtype": "Link", "label": "Workflow State",
                 "options": "Workflow State", "allow_on_submit": 1, "hidden": 1, "no_copy": 1},
            ],
            "permissions": [
                perm("System Manager", write=1, create=1, submit=1, cancel=1, delete=1),
                perm(R_INIT, write=1, create=1, submit=1),
                perm(R_APPR, write=1, submit=1),
                perm(R_READ, write=1, submit=1),
            ],
        }).insert(ignore_permissions=True)

    for email, (first, roles) in USERS.items():
        if not frappe.db.exists("User", email):
            frappe.get_doc({
                "doctype": "User", "email": email, "first_name": first, "send_welcome_email": 0,
                "user_type": "System User", "roles": [{"role": r} for r in roles],
            }).insert(ignore_permissions=True)

    if not frappe.db.exists("PM Workflow", WF):
        def st(state, doc_status=0, optional=0):
            return {"state": state, "doc_status": str(doc_status), "is_optional_state": optional,
                    "edit_permission_type": "Role", "allow_edit": "System Manager"}

        def tr(state, action, next_state, role, self_ok=1, priority="Medium"):
            return {"state": state, "action": action, "next_state": next_state, "approver_type": "Role",
                    "allowed": role, "allow_self_approval": self_ok, "priority": priority}

        frappe.get_doc({
            "doctype": "PM Workflow",
            "workflow_name": WF,
            "document_type": DT,
            "is_active": 1,
            "workflow_state_field": "workflow_state",
            "states": [st("Draft", optional=1), st("Pending L1", optional=1), st("Pending L2"),
                       st("Approved", doc_status=1), st("Rejected", optional=1)],
            "transitions": [
                tr("Draft", "Send for Approval", "Pending L1", R_INIT),
                tr("Pending L1", "Approve", "Pending L2", R_APPR, self_ok=0),
                tr("Pending L1", "Query", "Draft", R_APPR),
                tr("Pending L1", "Reject", "Rejected", R_APPR),
                tr("Pending L2", "Approve", "Approved", R_APPR, self_ok=0, priority="Critical"),
                tr("Pending L2", "Reject", "Rejected", R_APPR),
                tr("Rejected", "Send for Approval", "Pending L1", R_INIT),
            ],
        }).insert(ignore_permissions=True)
    frappe.db.commit()


def _fixture_ready() -> bool:
    return bool(frappe.db.exists("PM Workflow", WF) and frappe.db.exists("DocType", DT))


class InboxCase(FrappeTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if not _fixture_ready():
            raise __import__("unittest").SkipTest("run setup_e2e_fixture on a test site first")

    def setUp(self):
        from permission_manager.permission_manager.api.approver_away import clear_cache

        clear_cache()
        # request-scoped caches: a real request starts with none, a test run shares one process
        for key in ("pm_active_wf_cache", "pm_role_holders_cache", "pm_user_enabled_cache",
                    "pm_request_wf_cache"):
            setattr(frappe.local, key, {})
        frappe.set_user("Administrator")

    def tearDown(self):
        frappe.set_user("Administrator")

    # helpers
    def raise_doc(self, owner=U_INIT, party="ACME Trading", amount=1500, send=True):
        from permission_manager.permission_manager.workflow import apply_workflow

        frappe.set_user(owner)
        doc = frappe.get_doc({"doctype": DT, "party_name": party, "grand_total": amount,
                              "remarks": "Needed for the Doha job"}).insert()
        if send:
            apply_workflow(doc.as_dict(), "Send for Approval")
        frappe.set_user("Administrator")
        return doc.name

    def inbox_row(self, user, docname):
        from permission_manager.permission_manager.api.approvals import get_my_pending_approvals

        frappe.set_user(user)
        rows = [i for g in get_my_pending_approvals()["groups"] for i in g["items"] if i["docname"] == docname]
        frappe.set_user("Administrator")
        return rows[0] if rows else None

    def apply(self, user, docname, action, **kw):
        from permission_manager.permission_manager.api.approvals import quick_apply_workflow_action

        frappe.set_user(user)
        try:
            return quick_apply_workflow_action(DT, docname, action, **kw)
        finally:
            frappe.set_user("Administrator")

    def state(self, docname):
        return frappe.db.get_value(DT, docname, "workflow_state")


class TestPendingRows(InboxCase):
    def test_row_carries_party_amount_and_the_rules(self):
        name = self.raise_doc()
        row = self.inbox_row(U_A, name)
        self.assertIsNotNone(row)
        self.assertEqual(row["party"], "ACME Trading")
        self.assertIn("1,500", row["amount_display"])
        self.assertEqual(row["bulk_approve"], "Approve")
        # the old page pressed the second action, which here is Query
        self.assertEqual(row["bulk_reject"], "Reject")
        self.assertTrue(row["action_meta"]["Reject"]["requires_comment"])
        self.assertFalse(row["action_meta"]["Approve"]["requires_comment"])
        self.assertFalse(row["action_meta"]["Approve"]["self_blocked"])
        self.assertEqual(row["waiting_days"], 0)

    def test_own_document_hides_the_step_the_engine_refuses(self):
        name = self.raise_doc(owner=U_SELF)
        row = self.inbox_row(U_SELF, name)
        self.assertIsNotNone(row)
        self.assertTrue(row["action_meta"]["Approve"]["self_blocked"])
        self.assertFalse(row["action_meta"]["Query"]["self_blocked"])
        self.assertEqual(row["bulk_approve"], "")
        with self.assertRaises(frappe.ValidationError):
            self.apply(U_SELF, name, "Approve")

    def test_an_outsider_sees_nothing(self):
        name = self.raise_doc()
        self.assertIsNone(self.inbox_row(U_OUT, name))


class TestApplying(InboxCase):
    def test_reject_without_a_reason_is_refused_and_nothing_moves(self):
        name = self.raise_doc()
        with self.assertRaises(frappe.ValidationError):
            self.apply(U_A, name, "Reject", comment="", enforce_reason=1)
        self.assertEqual(self.state(name), "Pending L1")

    def test_reject_with_a_reason_tells_the_initiator(self):
        name = self.raise_doc()
        self.apply(U_A, name, "Reject", comment="Wrong supplier", enforce_reason=1, expected_state="Pending L1")
        self.assertEqual(self.state(name), "Rejected")
        logs = frappe.get_all("Notification Log", filters={"for_user": U_INIT, "document_name": name},
                              pluck="subject")
        self.assertTrue(any("rejected" in (s or "").lower() for s in logs), logs)

    def test_the_configured_priority_of_the_next_step_survives(self):
        """Approve with no priority must not overwrite L2's configured Critical with Medium."""
        name = self.raise_doc()
        self.apply(U_A, name, "Approve", expected_state="Pending L1")
        self.assertEqual(self.state(name), "Pending L2")
        prio = frappe.db.get_value("PM Workflow Action",
                                   {"reference_doctype": DT, "reference_name": name,
                                    "workflow_state": "Pending L2", "status": "Open"}, "priority")
        self.assertEqual(prio, "Critical")

    def test_someone_else_got_there_first(self):
        name = self.raise_doc()
        self.apply(U_B, name, "Approve", expected_state="Pending L1")
        with self.assertRaises(frappe.ValidationError) as ctx:
            self.apply(U_A, name, "Approve", expected_state="Pending L1")
        self.assertIn("already moved", str(ctx.exception))

    def test_final_approval_tells_the_initiator(self):
        name = self.raise_doc()
        self.apply(U_A, name, "Approve", expected_state="Pending L1")
        self.apply(U_B, name, "Approve", expected_state="Pending L2")
        self.assertEqual(frappe.db.get_value(DT, name, "docstatus"), 1)
        logs = frappe.get_all("Notification Log", filters={"for_user": U_INIT, "document_name": name},
                              pluck="subject")
        self.assertTrue(any("approved" in (s or "").lower() for s in logs), logs)

    def test_forward_to_somebody_who_cannot_open_it_is_refused(self):
        from permission_manager.permission_manager.doctype.pm_workflow_action.pm_workflow_action import (
            forward_workflow_action,
        )

        name = self.raise_doc()
        row = self.inbox_row(U_A, name)
        frappe.set_user(U_A)
        try:
            with self.assertRaises(frappe.ValidationError):
                forward_workflow_action(row["name"], U_OUT)
            self.assertTrue(forward_workflow_action(row["name"], U_B)["adhoc_action"])
        finally:
            frappe.set_user("Administrator")


class TestInitiator(InboxCase):
    def test_my_requests_lists_the_document_and_who_holds_it(self):
        from permission_manager.permission_manager.api.approval_requests import get_my_requests

        name = self.raise_doc()
        frappe.set_user(U_INIT)
        rows = [r for r in get_my_requests() if r["docname"] == name]
        frappe.set_user("Administrator")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["state"], "Pending L1")
        self.assertFalse(row["no_eligible_approver"])
        self.assertTrue(row["can_withdraw"])
        self.assertTrue(row["can_remind"])
        self.assertIn(R_APPR, row["with_text"])

    def test_withdraw_returns_it_to_draft_with_the_reason_on_record(self):
        from permission_manager.permission_manager.api.approval_requests import withdraw_request

        name = self.raise_doc()
        frappe.set_user(U_A)
        with self.assertRaises(frappe.PermissionError):
            withdraw_request(DT, name, "not mine")
        frappe.set_user(U_INIT)
        with self.assertRaises(frappe.ValidationError):
            withdraw_request(DT, name, "  ")
        withdraw_request(DT, name, "Wrong amount")
        frappe.set_user("Administrator")
        self.assertEqual(self.state(name), "Draft")
        self.assertFalse(frappe.db.exists("PM Workflow Action", {
            "reference_doctype": DT, "reference_name": name, "workflow_state": "Pending L1",
            "status": ["in", ["Open", "Forwarded"]]}))
        comments = frappe.get_all("Comment", filters={"reference_doctype": DT, "reference_name": name,
                                                      "comment_type": "Workflow"}, pluck="content")
        self.assertTrue(any("Wrong amount" in (c or "") for c in comments))
        frappe.set_user(U_INIT)
        with self.assertRaises(frappe.ValidationError):
            withdraw_request(DT, name, "again")

    def test_remind_once_a_day(self):
        from permission_manager.permission_manager.api.approval_requests import remind_approver

        name = self.raise_doc()
        frappe.set_user(U_INIT)
        sent = remind_approver(DT, name)["reminded"]
        self.assertGreaterEqual(sent, 2)
        with self.assertRaises(frappe.ValidationError):
            remind_approver(DT, name)
        frappe.set_user("Administrator")
        to = frappe.get_all("Notification Log", filters={"document_name": name, "subject": ["like", "Reminder%"]},
                            pluck="for_user")
        self.assertIn(U_A, to)
        self.assertIn(U_B, to)

    def test_preview_shows_the_remarks_and_attachments(self):
        from permission_manager.permission_manager.api.approval_preview import get_approval_preview

        name = self.raise_doc()
        frappe.get_doc({"doctype": "File", "file_name": "quote.txt", "content": "quote",
                        "attached_to_doctype": DT, "attached_to_name": name, "is_private": 1}).insert(
            ignore_permissions=True)
        frappe.set_user(U_A)
        data = get_approval_preview(DT, name)
        frappe.set_user("Administrator")
        self.assertTrue(any("Doha" in n["text"] for n in data["notes"]))
        self.assertTrue(any("quote" in (f["file_name"] or "") for f in data["attachments"]))

    def test_light_request_list_is_a_count(self):
        from permission_manager.permission_manager.api.approval_requests import get_my_requests

        name = self.raise_doc()
        frappe.set_user(U_INIT)
        light = get_my_requests(light=1)
        frappe.set_user("Administrator")
        self.assertIn({"doctype": DT, "docname": name}, light)

    def test_daily_stuck_check_runs_and_skips_sent_back_documents(self):
        from permission_manager.permission_manager.api.approval_requests import flag_stuck_approvals

        name = self.raise_doc()
        self.apply(U_A, name, "Reject", comment="no", enforce_reason=1)
        before = frappe.db.count("Notification Log", {"subject": ["like", "%nobody able to act%"]})
        flag_stuck_approvals()
        after = frappe.db.count("Notification Log", {"subject": ["like", "%nobody able to act%"]})
        # every approval in the fixture has holders, so nothing to report
        self.assertEqual(before, after)

    def test_nobody_able_to_act_is_reported(self):
        from permission_manager.permission_manager.api.approval_requests import approver_picture

        name = self.raise_doc()
        doc = frappe.get_doc(DT, name)
        nobody = approver_picture(frappe._dict(name="x", assigned_to=None), doc,
                                  [frappe._dict(approver_type="Role", approver="_Test PM Role Nobody Holds")])
        self.assertFalse(nobody["eligible"])
        somebody = approver_picture(frappe._dict(name="x", assigned_to=None), doc,
                                    [frappe._dict(approver_type="Role", approver=R_APPR)])
        self.assertTrue(somebody["eligible"])


class TestAway(InboxCase):
    def test_substitute_covers_the_role_queue_while_the_absence_runs(self):
        from permission_manager.permission_manager.api.approver_away import (
            clear_cache,
            end_my_away,
            set_my_away,
        )
        from permission_manager.permission_manager.workflow import get_transitions

        name = self.raise_doc()
        self.assertIsNone(self.inbox_row(U_COVER, name))

        frappe.set_user(U_A)
        with self.assertRaises(frappe.ValidationError):
            set_my_away(U_A, nowdate(), add_days(nowdate(), 3))
        away = set_my_away(U_COVER, nowdate(), add_days(nowdate(), 3), "leave")
        frappe.set_user("Administrator")
        clear_cache()

        row = self.inbox_row(U_COVER, name)
        self.assertIsNotNone(row)
        self.assertTrue(row["covering_for"])
        frappe.set_user(U_COVER)
        actions = [t.action for t in get_transitions(frappe.get_doc(DT, name))]
        frappe.set_user("Administrator")
        self.assertIn("Approve", actions)

        frappe.set_user(U_A)
        end_my_away(away["name"])
        frappe.set_user("Administrator")
        clear_cache()
        self.assertIsNone(self.inbox_row(U_COVER, name))
        frappe.set_user(U_COVER)
        self.assertEqual([t.action for t in get_transitions(frappe.get_doc(DT, name))], [])
        frappe.set_user("Administrator")

    def test_a_stand_in_never_approves_the_absent_approvers_own_document(self):
        from permission_manager.permission_manager.api.approver_away import (
            clear_cache,
            end_my_away,
            set_my_away,
        )
        from permission_manager.permission_manager.workflow import get_transitions

        own = self.raise_doc(owner=U_SELF)
        other = self.raise_doc()
        frappe.set_user(U_SELF)
        away = set_my_away(U_COVER, nowdate(), add_days(nowdate(), 2))
        frappe.set_user("Administrator")
        clear_cache()
        try:
            self.assertIsNone(self.inbox_row(U_COVER, own))
            self.assertIsNotNone(self.inbox_row(U_COVER, other))
            frappe.set_user(U_COVER)
            self.assertEqual([t.action for t in get_transitions(frappe.get_doc(DT, own))], [])
        finally:
            frappe.set_user(U_SELF)
            end_my_away(away["name"])
            frappe.set_user("Administrator")
            clear_cache()


class TestReviewFixes(InboxCase):
    def test_holders_past_the_cap_still_count(self):
        from unittest import mock

        from permission_manager.permission_manager.api import approval_requests

        name = self.raise_doc()
        doc = frappe.get_doc(DT, name)
        with mock.patch.object(approval_requests, "HOLDER_CHECK_CAP", 0):
            picture = approval_requests.approver_picture(
                frappe._dict(name="x", assigned_to=None), doc,
                [frappe._dict(approver_type="Role", approver=R_APPR)])
        self.assertTrue(picture["eligible"])

    def test_quick_apply_says_nothing_to_somebody_who_cannot_read(self):
        name = self.raise_doc()
        with self.assertRaises(frappe.PermissionError):
            self.apply(U_OUT, name, "Approve", expected_state="Draft")

    def test_a_draft_not_yet_sent_is_not_a_request(self):
        """Some workflows open an action at the first state for whoever may send it; that draft is
        with its author, so My Requests and the stuck digest leave it out."""
        from permission_manager.permission_manager.api.approval_requests import get_my_requests

        name = self.raise_doc(send=False)
        frappe.get_doc({"doctype": "PM Workflow Action", "reference_doctype": DT, "reference_name": name,
                        "workflow_state": "Draft", "status": "Open", "priority": "Medium",
                        "permitted_roles": [{"approver_type": "Role", "approver": R_INIT}]}).insert(
            ignore_permissions=True)
        frappe.set_user(U_INIT)
        try:
            self.assertNotIn(name, [r["docname"] for r in get_my_requests()])
            self.assertNotIn(name, [r["docname"] for r in get_my_requests(light=1)])
        finally:
            frappe.set_user("Administrator")

    def test_actions_of_a_switched_off_workflow_are_not_requests(self):
        from permission_manager.permission_manager.api.approval_requests import get_my_requests

        name = self.raise_doc()
        frappe.db.set_value("PM Workflow", WF, "is_active", 0)
        try:
            frappe.set_user(U_INIT)
            self.assertNotIn(name, [r["docname"] for r in get_my_requests()])
        finally:
            frappe.set_user("Administrator")
            frappe.db.set_value("PM Workflow", WF, "is_active", 1)



class TestComingToYou(InboxCase):
    def test_a_later_step_sees_the_document_before_it_arrives(self):
        from permission_manager.permission_manager.api.approval_requests import get_upcoming_approvals
        from permission_manager.permission_manager.api.approvals import get_document_lifecycle

        name = self.raise_doc()
        row = frappe.db.get_value("PM Workflow Transition",
                                  {"parent": WF, "state": "Pending L2", "action": "Approve"}, "name")
        frappe.db.set_value("PM Workflow Transition", row, "allowed", R_READ)
        try:
            frappe.set_user(U_COVER)
            mine = [r for r in get_upcoming_approvals() if r["docname"] == name]
            self.assertEqual(len(mine), 1)
            self.assertEqual(mine[0]["reaches_at"], "Pending L2")
            self.assertEqual(mine[0]["steps_away"], 1)
            # the approver of the step it is at has it in Pending, not coming
            frappe.set_user(U_A)
            self.assertNotIn(name, [r["docname"] for r in get_upcoming_approvals()])
            # nobody outside the chain sees it coming
            frappe.set_user(U_OUT)
            self.assertEqual(get_upcoming_approvals(), [])
            # every step carries its people, not only the current one
            frappe.set_user("Administrator")
            chain = get_document_lifecycle(DT, name)["chain"]
            later = next(s for s in chain if s["state"] == "Pending L2")
            self.assertIn(U_COVER, [u["user"] for h in later["holders"] for u in h["users"]])
        finally:
            frappe.set_user("Administrator")
            frappe.db.set_value("PM Workflow Transition", row, "allowed", R_APPR)
