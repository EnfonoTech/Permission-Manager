# permission_manager/permission_manager/api/test_inbox_followups.py
"""Three things the approvals page got wrong after the first round of fixes.

* Analytics handed every user the whole site's oldest documents and a ranking of approvers.
* Where one action name branches on a condition, the page described the first branch listed, not
  the one the engine would take.
* A substitute covering an absence was never told: no bell, no email, and the reminders went to
  the person who was away.

Mock-based on purpose: these are about which rows are read and who is told, not about the
database, so they run the same on a bench and on a laptop.
"""

import datetime
from unittest import TestCase, mock

import frappe
import frappe.permissions
import frappe.utils.user
from frappe.model.document import Document

from permission_manager.permission_manager import workflow as engine_workflow
from permission_manager.permission_manager.api import (
    approval_outcome,
    approval_requests,
    approvals,
    approver_away,
    inbox_rules,
    notification_scope,
)
from permission_manager.permission_manager.doctype.pm_workflow_action import (
    pm_workflow_action as action_engine,
)

ME = "me@x.com"
AWAY = "away@x.com"
COVER = "cover@x.com"
DOCTYPE = "Purchase Order"


class FakeDoc(Document):
    """A real Document subclass without a database behind it."""

    def __init__(self, **values):
        self.__dict__.update(values)

    def get(self, key, default=None):
        return self.__dict__.get(key, default)

    def as_dict(self, *args, **kwargs):
        return frappe._dict(self.__dict__)

    def check_permission(self, *args, **kwargs):
        pass


#: The conditions the fixtures use, answered here instead of by the engine's sandbox (which
#: needs a site).
CONDITIONS = {
    "big": lambda doc: doc.get("grand_total") > 1000,
    "small": lambda doc: doc.get("grand_total") <= 1000,
    "never": lambda doc: False,
}


def answer_condition(row, doc):
    return not row.condition or CONDITIONS[row.condition](doc)


def transition(idx, action, next_state, condition=None, **extra):
    row = frappe._dict(
        parent="WF", idx=idx, state="Pending", action=action, next_state=next_state,
        allowed="Approver", approver_type="Role", use_approver_matrix=0, matrix_fallback_role=None,
        allow_self_approval=1, require_attachment=0, require_comment=0,
        is_return_for_correction=0, condition=condition,
    )
    row.update(extra)
    return row


class Patching(TestCase):
    def setUp(self):
        # the clock helpers read System Settings, which a mocked database cannot answer
        self.patch(approvals, "now_datetime", datetime.datetime.now)
        self.patch(approval_requests, "now_datetime", datetime.datetime.now)
        self.patch(approver_away, "nowdate", lambda: datetime.date.today().isoformat())

    def patch(self, target, name, new):
        patcher = mock.patch.object(target, name, new, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        return new


# ─── The branch the engine would take ────────────────────────────────────────

class TestPickTransitions(TestCase):
    ROWS = [
        transition(1, "Approve", "Pending CFO", "big"),
        transition(2, "Approve", "Approved", "small"),
        transition(3, "Reject", "Rejected"),
    ]

    def names(self, picked):
        return [(t.action, t.next_state) for t in picked]

    def test_the_branch_whose_condition_holds_wins_over_the_first_listed(self):
        picked = inbox_rules.pick_transitions(self.ROWS, lambda t: t.condition == "small")
        self.assertEqual(self.names(picked), [("Approve", "Approved"), ("Reject", "Rejected")])

    def test_an_action_no_branch_allows_is_left_out(self):
        picked = inbox_rules.pick_transitions(self.ROWS, lambda t: False)
        self.assertEqual(self.names(picked), [("Reject", "Rejected")])

    def test_a_transition_without_a_condition_is_never_asked_about(self):
        asked = []
        inbox_rules.pick_transitions(self.ROWS, lambda t: asked.append(t.next_state) or True)
        self.assertNotIn("Rejected", asked)

    def test_no_condition_check_takes_the_first_listed(self):
        """Administrator is not held to conditions by the engine either."""
        picked = inbox_rules.pick_transitions(self.ROWS, None)
        self.assertEqual(self.names(picked), [("Approve", "Pending CFO"), ("Reject", "Rejected")])


class TestPendingRowFollowsConditions(Patching):
    TRANSITIONS = [
        transition(1, "Approve", "Pending CFO", "big", require_comment=1),
        transition(2, "Approve", "Approved", "small"),
        transition(3, "Reject", "Rejected"),
    ]

    def row(self, grand_total=500, user=ME, load=None, transitions=None):
        action = frappe._dict(
            name="ACT-1", reference_doctype=DOCTYPE, reference_name="PO-1", status="Open",
            workflow_state="Pending", assigned_to=None, for_submitter="raiser@x.com",
            creation=datetime.datetime.now(), priority="Medium", is_adhoc=0, adhoc_for=None,
            return_to_originator=0, completed_by=None,
        )
        tables = {
            "PM Workflow Action": [action],
            "PM Workflow Action Permitted Role": [
                frappe._dict(parent="ACT-1", approver_type="Role", approver="Approver")],
            "PM Workflow": [frappe._dict(name="WF", document_type=DOCTYPE)],
            "PM Workflow Transition": transitions or self.TRANSITIONS,
        }

        def get_all(doctype, filters=None, fields=None, **kwargs):
            # only the fields asked for, as the database would answer
            return [frappe._dict({f: r.get(f) for f in fields}) for r in tables[doctype]]

        doc = FakeDoc(doctype=DOCTYPE, name="PO-1", grand_total=grand_total, owner="raiser@x.com")
        self.patch(frappe, "session", frappe._dict(user=user))
        self.patch(frappe, "get_roles", lambda *a: ["Approver"])
        self.patch(frappe, "get_all", get_all)
        self.patch(frappe, "get_doc", load or (lambda *a, **k: doc))
        self.patch(frappe, "db", mock.MagicMock(**{"has_column.return_value": False}))
        self.patch(frappe.utils, "format_datetime", lambda *a, **k: "")
        self.patch(approvals, "_hidden_doctypes", lambda: [])
        self.patch(approvals, "_only_pending_docs", lambda actions: actions)
        self.patch(approvals, "_documents_user_can_open", lambda pairs, user=None: set(pairs))
        self.patch(approvals, "_returns_among", lambda pairs: set())
        self.patch(approvals, "_doc_facts", lambda pairs: {})
        self.patch(approvals, "_full_names", lambda users: {})
        self.patch(engine_workflow, "is_transition_condition_satisfied", answer_condition)
        self.patch(approver_away, "delegated_roles", lambda *a: {})

        data = approvals._pm_pending_approvals()
        return data["groups"][0]["items"][0]

    def test_the_row_says_where_the_document_would_really_go(self):
        meta = self.row(grand_total=500)["action_meta"]
        self.assertEqual(meta["Approve"]["next_state"], "Approved")
        # and the rules are that branch's rules
        self.assertFalse(meta["Approve"]["requires_comment"])

    def test_the_other_branch_for_the_other_document(self):
        meta = self.row(grand_total=5000)["action_meta"]
        self.assertEqual(meta["Approve"]["next_state"], "Pending CFO")
        self.assertTrue(meta["Approve"]["requires_comment"])

    def test_an_action_the_engine_would_refuse_is_not_offered(self):
        row = self.row(transitions=[transition(1, "Approve", "Approved", "never"),
                                    transition(2, "Reject", "Rejected")])
        self.assertEqual(row["available_actions"], ["Reject"])
        self.assertEqual(row["bulk_approve"], "")

    def test_administrator_is_not_held_to_conditions(self):
        meta = self.row(grand_total=500, user="Administrator")["action_meta"]
        self.assertEqual(meta["Approve"]["next_state"], "Pending CFO")

    def test_a_document_that_cannot_be_read_keeps_its_buttons(self):
        """The engine still decides on click; a row must not go dead because a load failed."""
        row = self.row(load=mock.MagicMock(side_effect=Exception("broken")))
        self.assertEqual(row["available_actions"], ["Approve", "Reject"])


class TestReasonFollowsTheBranch(Patching):
    def test_a_reason_the_taken_branch_requires_is_asked_for(self):
        doc = FakeDoc(doctype=DOCTYPE, name="PO-1", workflow_state="Pending")
        taken = transition(2, "Approve", "Approved", require_comment=1)
        first_listed = frappe._dict(require_comment=0, is_return_for_correction=0)
        apply = mock.MagicMock()

        self.patch(frappe, "get_doc", lambda *a, **k: doc)
        self.patch(frappe, "db", mock.MagicMock(**{"get_value.return_value": first_listed}))
        self.patch(engine_workflow, "get_workflow",
                   lambda *a: frappe._dict(name="WF", workflow_state_field="workflow_state"))
        self.patch(engine_workflow, "get_transitions", lambda *a, **k: [taken])
        self.patch(engine_workflow, "apply_workflow", apply)

        with self.assertRaises(frappe.ValidationError):
            approvals.quick_apply_workflow_action(DOCTYPE, "PO-1", "Approve", enforce_reason=1)
        apply.assert_not_called()


# ─── Analytics shows a user their own work ───────────────────────────────────

class TestAnalyticsScope(Patching):
    def pending(self, docname, days, is_waiting=False):
        return {"doctype": DOCTYPE, "transaction": DOCTYPE, "docname": docname, "state": "Pending",
                "days": days, "doc_url": "/app/purchase-order/" + docname, "is_waiting": is_waiting}

    def run_as(self, roles, open_rows=()):
        now = datetime.datetime.now()
        queries = []

        def completed_by(user):
            return frappe._dict(reference_doctype=DOCTYPE, completed_by=user,
                                creation=now - datetime.timedelta(days=2), modified=now)

        def get_all(doctype, filters=None, fields=None, limit=None, **kwargs):
            queries.append(filters or {})
            if (filters or {}).get("status") == "Open":
                return list(open_rows)[:limit]
            if (filters or {}).get("completed_by") == ME:
                return [completed_by(ME)]
            return [completed_by(ME), completed_by("boss@x.com"), completed_by("boss@x.com")]

        self.patch(frappe, "session", frappe._dict(user=ME))
        self.patch(frappe, "get_roles", lambda *a: roles)
        self.patch(frappe, "get_all", get_all)
        self.patch(frappe, "db", mock.MagicMock(**{
            "count.return_value": len(open_rows), "get_value.return_value": "Somebody"}))
        self.patch(approvals, "_returns_among", lambda pairs: set())
        self.patch(approvals, "get_my_pending_approvals", lambda: {"groups": [{"items": [
            self.pending("PO-MINE-NEW", 3),
            self.pending("PO-MINE-OLD", 40),
            self.pending("PO-FORWARDED", 90, is_waiting=True),
        ]}]})
        return approvals.get_approval_analytics(), queries

    def test_an_ordinary_user_reads_only_their_own_actions(self):
        data, queries = self.run_as(["Approver"])
        self.assertEqual(data.get("scope"), "mine")
        self.assertTrue(queries)
        for filters in queries:
            self.assertEqual(filters.get("completed_by"), ME, filters)
        self.assertEqual(data["top_approvers"], [])
        self.assertEqual([r["docname"] for r in data["longest_pending"]], ["PO-MINE-OLD", "PO-MINE-NEW"])
        self.assertEqual(data["summary"], {"total_open": 2, "completed_last_30d": 1, "overdue": 1})
        self.assertEqual(data["volume_by_doctype"], [{"doctype": DOCTYPE, "count": 1, "avg_days": 2.0}])

    def test_a_system_manager_sees_the_site_and_every_overdue_row_is_counted(self):
        old = datetime.datetime.now() - datetime.timedelta(days=45)
        rows = [frappe._dict(reference_doctype=DOCTYPE, reference_name="PO-%02d" % i,
                             workflow_state="Pending", creation=old, assigned_to=None)
                for i in range(15)]
        data, _queries = self.run_as(["System Manager"], open_rows=rows)
        self.assertEqual(data["summary"]["total_open"], 15)
        self.assertEqual(data["summary"]["overdue"], 15)
        self.assertEqual(len(data["longest_pending"]), 10)
        self.assertEqual(data["top_approvers"][0]["user"], "boss@x.com")
        self.assertEqual(data.get("scope"), "all")


# ─── Telling the substitute ──────────────────────────────────────────────────

class TestRoleCover(Patching):
    def cover(self, delegations=None, original_can=True, sub_can=True, raised_by=(),
              role="Approver", doc=None):
        if delegations is None:
            delegations = [self.delegation()]

        def get_all(doctype, filters=None, pluck=None, **kwargs):
            if doctype == "PM Approver Delegation":
                wanted = (filters or {}).get("substitute_approver")
                return [d for d in delegations if not wanted or d.substitute_approver == wanted]
            if doctype == "User":
                return list(filters["name"][1])
            raise AssertionError(doctype)

        def has_permission(doctype, ptype="read", doc=None, user=None, throw=False):
            return {AWAY: original_can, COVER: sub_can}.get(user, False)

        self.patch(frappe, "get_all", get_all)
        self.patch(frappe, "has_permission", has_permission)
        self.patch(frappe, "get_roles", lambda *a: ["Approver", "All", "System Manager"])
        self.patch(frappe, "db", mock.MagicMock(**{"get_value.return_value": AWAY}))
        self.patch(approver_away, "raisers_of", lambda doc: set(raised_by))
        approver_away.clear_cache()
        self.addCleanup(approver_away.clear_cache)
        return approver_away.role_cover(role, doc or FakeDoc(doctype=DOCTYPE, name="PO-1"))

    def delegation(self, **extra):
        row = frappe._dict(name="DEL-1", original_approver=AWAY, substitute_approver=COVER,
                           scope="All DocTypes", module=None, document_type_name=None)
        row.update(extra)
        return row

    def test_names_who_stands_in_for_whom(self):
        self.assertEqual(self.cover(), {AWAY: [COVER]})

    def test_no_cover_where_the_substitute_could_not_act(self):
        self.assertEqual(self.cover(original_can=False), {})
        self.assertEqual(self.cover(sub_can=False), {})
        self.assertEqual(self.cover(raised_by=[AWAY]), {})
        self.assertEqual(self.cover(role="System Manager"), {})

    def test_a_delegation_for_another_doctype_does_not_count(self):
        other = self.delegation(scope="Specific DocType", document_type_name="Sales Order")
        self.assertEqual(self.cover(delegations=[other]), {})

    def test_with_nobody_away_the_document_is_not_even_loaded(self):
        get_doc = self.patch(frappe, "get_doc", mock.MagicMock())
        named_only = frappe._dict(doctype=DOCTYPE, name="PO-1")
        self.assertEqual(self.cover(delegations=[], doc=named_only), {})
        get_doc.assert_not_called()

    def test_a_failure_here_never_reaches_the_save_that_asked(self):
        self.patch(frappe, "db", mock.MagicMock(**{"table_exists.side_effect": RuntimeError("down")}))
        self.patch(frappe, "log_error", mock.MagicMock())
        self.assertEqual(approver_away.role_cover("Approver", FakeDoc(doctype=DOCTYPE, name="PO-1")), {})


class TestHandToSubstitutes(Patching):
    def hand(self, holders, cover, exclude=()):
        self.patch(approver_away, "role_cover", lambda role, doc: cover)
        return approver_away.hand_to_substitutes(holders, "Approver", None, exclude=exclude)

    def test_the_absent_holder_is_replaced(self):
        self.assertEqual(self.hand([AWAY, ME], {AWAY: [COVER]}), [ME, COVER])

    def test_the_absent_holder_stays_when_the_substitute_is_the_one_asking(self):
        self.assertEqual(self.hand([AWAY], {AWAY: [COVER]}, exclude=(COVER,)), [AWAY])

    def test_nobody_away(self):
        self.assertEqual(self.hand([AWAY, ME], {}), [AWAY, ME])


class TestSubstituteIsTold(Patching):
    DOC = FakeDoc(doctype=DOCTYPE, name="PO-1", owner="raiser@x.com", modified="now")

    def setUp(self):
        super().setUp()
        self.patch(frappe, "session", frappe._dict(user="raiser@x.com"))
        self.patch(approver_away, "role_cover",
                   lambda role, doc: {AWAY: [COVER]} if role == "Approver" else {})

    def test_the_bell_and_chime_reach_the_substitute(self):
        told, chimed = [], []
        self.patch(notification_scope, "role_recipients", lambda *a, **k: {AWAY})
        self.patch(frappe, "db", mock.MagicMock())
        self.patch(frappe, "get_doc",
                   lambda spec: told.append(spec["for_user"]) or mock.MagicMock())
        self.patch(frappe, "publish_realtime", lambda **kw: chimed.append(kw["user"]))
        action_engine._push_inbox_notifications([("Role", "Approver", None, None)], self.DOC)
        self.assertEqual(sorted(told), [AWAY, COVER])
        self.assertEqual(sorted(chimed), [AWAY, COVER])

    def test_the_action_email_reaches_the_substitute(self):
        self.patch(action_engine, "get_users_with_role", lambda role: [AWAY])
        self.patch(action_engine, "get_workflow_action_url", lambda *a: "")
        self.patch(frappe.permissions, "has_permission", lambda *a, **k: True)
        self.patch(frappe, "db", mock.MagicMock(**{"get_value.side_effect": lambda d, u, f: u}))
        row = transition(1, "Approve", "Approved")
        data = action_engine.get_users_next_action_data([row], self.DOC)
        self.assertEqual(sorted(data), [AWAY, COVER])

    def test_the_scheduled_reminder_goes_to_the_substitute_instead(self):
        sent = {}
        self.patch(frappe.utils.user, "get_users_with_role", lambda role: [AWAY, ME])
        self.patch(frappe, "db", mock.MagicMock(**{"get_value.side_effect": lambda d, u, f: u}))
        self.patch(frappe, "sendmail", lambda **kw: sent.update(kw))
        self.patch(frappe.utils, "get_url", lambda *a: "")
        # both holders may open the document: only the absence is under test here
        self.patch(notification_scope, "users_who_may_open", lambda doc, users: set(users))
        action = frappe._dict(name="ACT-1", reference_doctype=DOCTYPE, reference_name="PO-1",
                              workflow_state="Pending", assigned_to=None)
        permitted = {"ACT-1": [frappe._dict(approver_type="Role", approver="Approver")]}
        approvals._send_sla_email(action, permitted, frappe._dict(escalation_email=None), 5, False)
        self.assertEqual(sorted(sent["recipients"]), sorted([ME, COVER]))

    def test_the_initiators_reminder_goes_to_the_substitute_instead(self):
        reached = []
        self.patch(frappe, "get_doc",
                   lambda *a: self.DOC if len(a) == 2 else mock.MagicMock())
        self.patch(frappe, "get_all", lambda *a, **k: [frappe._dict(
            name="ACT-1", assigned_to=None, workflow_state="Pending",
            creation=datetime.datetime.now())])
        self.patch(frappe.utils, "get_fullname", lambda u: u)
        self.patch(approval_requests, "get_url", lambda *a: "")
        self.patch(approval_requests, "_submitter_of", lambda doc: "raiser@x.com")
        self.patch(approval_requests, "_recent_reminders", lambda pairs: [])
        self.patch(approval_requests, "approver_picture", lambda *a: {
            "people": [], "eligible": True,
            "roles": [{"role": "Approver", "users": [AWAY], "count": 1, "capped": False}]})
        self.patch(approval_requests, "_notify_users",
                   lambda users, *a: reached.extend(users) or users)
        approval_requests.remind_approver(DOCTYPE, "PO-1")
        self.assertEqual(reached, [COVER])

    def test_the_substitutes_open_page_hears_that_it_closed(self):
        heard = []
        self.patch(notification_scope, "role_recipients", lambda *a, **k: {AWAY})
        self.patch(notification_scope, "users_who_may_open", lambda doc, users: set(users))
        self.patch(frappe, "get_doc", lambda *a: self.DOC)
        self.patch(frappe, "get_all",
                   lambda *a, **k: [frappe._dict(approver_type="Role", approver="Approver")])
        self.patch(frappe.utils, "get_fullname", lambda u: u)
        self.patch(frappe, "publish_realtime", lambda event, message, user=None: heard.append(user))
        approval_outcome.publish_actions_closed(DOCTYPE, "PO-1", ["ACT-1"], [], "actor@x.com")
        self.assertEqual(sorted(heard), [AWAY, COVER])
