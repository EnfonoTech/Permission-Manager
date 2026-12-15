# permission_manager/permission_manager/api/test_inbox_precision.py
"""My Approvals must be precise (only what really waits on you) and leak proof (nothing about a
document you may not open).

Found on a live copy (December 2026), checked as ordinary users:

* of 636 "Waiting on you" rows, 524 were drafts nobody had sent, 29 sent back, 12 forwarded away;
* rows carried buttons for documents the user could not open (a line-level restriction the list
  query does not apply);
* "Who can act now" named role holders who could not open the document;
* History said which state somebody acted FROM, not what they did;
* some documents waited with no action row at all, because the workflow changed under them.

Mock-based on purpose, so they run the same on a bench and on a laptop.
"""

import datetime
from unittest import TestCase, mock

import frappe
import frappe.utils.user
from frappe.model.document import Document

from permission_manager.permission_manager import workflow as engine_workflow
from permission_manager.permission_manager.api import (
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
OTHER = "other@x.com"
DOCTYPE = "Purchase Order"


class FakeDoc(Document):
    def __init__(self, **values):
        self.__dict__.update(values)

    def get(self, key, default=None):
        return self.__dict__.get(key, default)

    def as_dict(self, *args, **kwargs):
        return frappe._dict(self.__dict__)

    def check_permission(self, *args, **kwargs):
        pass

    def add_comment(self, *args, **kwargs):
        pass


class Patching(TestCase):
    def setUp(self):
        self.patch(approvals, "now_datetime", datetime.datetime.now)
        self.patch(approval_requests, "now_datetime", datetime.datetime.now)
        self.patch(frappe.utils, "format_datetime", lambda *a, **k: str(a[0]) if a else "")
        self.patch(frappe, "clear_last_message", lambda: None)

    def patch(self, target, name, new):
        patcher = mock.patch.object(target, name, new, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        return new


def meta_of(*actions, **flags):
    return {a: dict({"self_blocked": False, "is_return": False}, **flags) for a in actions}


# ─── What counts as waiting on you ───────────────────────────────────────────

class TestRowBucket(TestCase):
    def bucket(self, actions, start=False, docstatus=0, waiting=False, input_only=False, meta=None,
               adhoc=False):
        return inbox_rules.row_bucket(
            actions, meta if meta is not None else meta_of(*actions),
            state_is_start=start, docstatus=docstatus, is_waiting=waiting, input_only=input_only,
            is_adhoc=adhoc,
        )

    def test_input_asked_where_nothing_can_be_pressed_is_still_waiting_on_them(self):
        self.assertEqual(self.bucket([], input_only=True, adhoc=True), "decide")

    def test_a_draft_forwarded_to_you_by_name_waits_on_you(self):
        self.assertEqual(self.bucket(["Send for Approval"], start=True, adhoc=True), "decide")

    def test_approve_or_reject_is_a_decision(self):
        self.assertEqual(self.bucket(["Approve", "Reject"]), "decide")

    def test_an_unsent_draft_is_not(self):
        self.assertEqual(self.bucket(["Send for Approval"], start=True), "prepare")

    def test_submit_from_the_draft_state_is_not(self):
        self.assertEqual(self.bucket(["Send for Approval", "Submit"], start=True), "prepare")

    def test_a_first_state_that_offers_a_decision_is_one(self):
        """A change request starts at Pending with Approve and Reject."""
        self.assertEqual(self.bucket(["Approve", "Reject"], start=True), "decide")

    def test_asking_to_cancel_a_submitted_document_waits_on_nobody(self):
        self.assertEqual(self.bucket(["Request Cancellation"], start=True, docstatus=1), "optional")

    def test_resending_an_approved_master_waits_on_nobody(self):
        self.assertEqual(self.bucket(["Send for Approval"]), "optional")

    def test_an_unfamiliar_step_in_the_middle_of_a_chain_is_still_yours(self):
        self.assertEqual(self.bucket(["Escalate"]), "decide")

    def test_acceptance_and_cancellation_answers_are_decisions(self):
        self.assertEqual(self.bucket(["Accept", "Reject"]), "decide")
        self.assertEqual(self.bucket(["Approve Cancellation", "Reject Cancellation"]), "decide")

    def test_nothing_to_press_is_not_waiting_on_you(self):
        self.assertEqual(self.bucket([]), "blocked")

    def test_your_own_document_is_not_yours_to_decide(self):
        meta = meta_of("Approve", "Reject", self_blocked=True)
        self.assertEqual(self.bucket(["Approve", "Reject"], meta=meta), "blocked")

    def test_a_missing_file_does_not_remove_the_decision(self):
        meta = meta_of("Approve", attachment_missing=True)
        self.assertEqual(self.bucket(["Approve"], meta=meta), "decide")

    def test_forwarded_away(self):
        self.assertEqual(self.bucket([], waiting=True), "forwarded")

    def test_input_asked_of_a_reviewer_is_waiting_on_them(self):
        meta = meta_of("Approve", self_blocked=True)
        self.assertEqual(self.bucket(["Approve"], input_only=True, meta=meta), "decide")


class TestWithdrawOffer(TestCase):
    def offered(self, doctype=DOCTYPE, team=False, docstatus=0):
        return inbox_rules.offers_withdraw(
            doctype, team=team, docstatus=docstatus, has_open_action=True, has_draft_start=True)

    def test_my_own_waiting_document_can_be_pulled_back(self):
        self.assertTrue(self.offered())

    def test_not_my_teams_and_not_a_submitted_one(self):
        self.assertFalse(self.offered(team=True))
        self.assertFalse(self.offered(docstatus=1))

    def test_listing_stock_transfers_adds_no_way_to_withdraw_them(self):
        self.assertFalse(self.offered(doctype="Stock Entry"))


# ─── The pending list ────────────────────────────────────────────────────────

def transition(state, action, next_state, role="Approver"):
    return frappe._dict(
        parent="WF", idx=1, state=state, action=action, next_state=next_state, allowed=role,
        approver_type="Role", use_approver_matrix=0, matrix_fallback_role=None,
        allow_self_approval=1, require_attachment=0, require_comment=0,
        is_return_for_correction=0, condition=None,
    )


class TestPendingList(Patching):
    TRANSITIONS = [
        transition("Draft", "Send for Approval", "Pending"),
        transition("Pending", "Approve", "Approved"),
        transition("Pending", "Reject", "Rejected"),
        transition("Pending CFO", "Approve", "Approved", role="CFO"),
    ]

    def payload(self, rows, openable=None, user=ME):
        """rows: (docname, state, extra action fields)."""
        actions, permitted = [], []
        for docname, state, extra in rows:
            action = frappe._dict(
                name="ACT-" + docname, reference_doctype=DOCTYPE, reference_name=docname,
                status="Open", workflow_state=state, assigned_to=None, for_submitter=OTHER,
                creation=datetime.datetime.now(), priority="Medium", is_adhoc=0, adhoc_for=None,
                return_to_originator=0, completed_by=None, doc_creation=None,
            )
            action.update(extra)
            actions.append(action)
            permitted.append(frappe._dict(parent=action.name, approver_type="Role", approver="Approver"))

        tables = {
            "PM Workflow Action Permitted Role": permitted,
            "PM Workflow": [frappe._dict(name="WF", document_type=DOCTYPE)],
            "PM Workflow Transition": self.TRANSITIONS,
            "PM Workflow Document State": [
                frappe._dict(parent="WF", state=s, doc_status="0", idx=i)
                for i, s in enumerate(["Draft", "Pending", "Pending CFO", "Rejected"], 1)
            ],
        }

        def get_all(doctype, filters=None, fields=None, **kwargs):
            if doctype == "PM Workflow Action":
                return [] if "adhoc_for" in (filters or {}) else actions
            return [frappe._dict(r) for r in tables.get(doctype, [])]

        facts = {
            (DOCTYPE, docname): frappe._dict(owner=OTHER, party="Secret Supplier", amount=900.0,
                                             currency="BHD", company="Co", docstatus=0)
            for docname, _state, _extra in rows
        }
        readable = {(DOCTYPE, r[0]) for r in rows} if openable is None else {(DOCTYPE, n) for n in openable}

        self.patch(frappe, "session", frappe._dict(user=user))
        self.patch(frappe, "get_roles", lambda *a: ["Approver"])
        self.patch(frappe, "get_all", get_all)
        self.patch(frappe, "db", mock.MagicMock(**{"has_column.return_value": False}))
        self.patch(approvals, "_hidden_doctypes", lambda: [])
        self.patch(approvals, "_only_pending_docs", lambda a: a)
        self.patch(approvals, "sent_back_states", lambda: {DOCTYPE: {"Rejected"}})
        self.patch(approvals, "_documents_user_can_open",
                   lambda pairs, user=None: set(pairs) & readable)
        self.patch(approvals, "_returns_among", lambda pairs: set())
        self.patch(approvals, "_doc_facts", lambda pairs: facts)
        self.patch(approvals, "_full_names", lambda users: {u: u for u in users if u})
        self.patch(approvals, "_format_amount", lambda a, c: "%s %s" % (c, a) if a else "")
        self.patch(approvals, "_condition_check", lambda *a: (lambda t: True))
        self.patch(approver_away, "delegated_roles", lambda *a: {})
        return approvals._pm_pending_approvals()

    def listed(self, data):
        return sorted(i["docname"] for g in data["groups"] for i in g["items"])

    def test_only_decisions_are_listed_and_counted(self):
        data = self.payload([("PO-1", "Pending", {}), ("PO-2", "Draft", {}), ("PO-3", "Rejected", {})])
        self.assertEqual(self.listed(data), ["PO-1"])
        self.assertEqual(data["needs_you"], 1)
        self.assertEqual(data["total"], 1)

    def test_drafts_are_kept_aside_not_lost(self):
        data = self.payload([("PO-2", "Draft", {})])
        self.assertEqual([(i["docname"], i["bucket"]) for i in data["others"]], [("PO-2", "prepare")])
        self.assertEqual(data["others"][0]["available_actions"], ["Send for Approval"])

    def test_a_forwarded_row_is_listed_but_not_counted(self):
        data = self.payload([("PO-1", "Pending", {"status": "Forwarded", "completed_by": ME})])
        self.assertEqual(self.listed(data), ["PO-1"])
        self.assertEqual(data["needs_you"], 0)

    def test_somebody_elses_step_offers_no_buttons_and_is_not_listed(self):
        """The CFO's step: my role is on the action row but on no transition of that state."""
        data = self.payload([("PO-4", "Pending CFO", {})])
        self.assertEqual(self.listed(data), [])
        self.assertEqual(data["others"], [])

    def test_a_row_pinned_to_me_on_a_document_i_cannot_open_says_nothing_about_it(self):
        data = self.payload([("PO-5", "Pending", {"assigned_to": ME})], openable=[])
        self.assertEqual(self.listed(data), [])
        row = data["others"][0]
        self.assertEqual(row["bucket"], "no_access")
        self.assertEqual(
            (row["party"], row["amount"], row["amount_display"], row["company"], row["creator"]),
            ("", 0, "", "", ""))
        self.assertEqual(row["available_actions"], [])
        self.assertEqual(row["action_meta"], {})

    def test_a_forwarded_row_i_can_no_longer_open_is_stripped_too(self):
        data = self.payload([("PO-6", "Pending", {"status": "Forwarded", "completed_by": ME})], openable=[])
        self.assertEqual(self.listed(data), [])
        self.assertEqual(data["others"][0]["party"], "")


# ─── The document check is the authority ─────────────────────────────────────

class TestDocumentCheck(Patching):
    def setUp(self):
        super().setUp()
        self.patch(frappe, "session", frappe._dict(user=ME))
        self.patch(frappe, "get_list", lambda dt, filters=None, **k: list(filters["name"][1]))
        self.patch(frappe, "get_cached_doc", lambda dt, name: FakeDoc(doctype=dt, name=name))

    def test_a_line_level_restriction_the_list_query_misses_is_honoured(self):
        self.patch(frappe, "has_permission", lambda dt, ptype, doc=None, user=None, **k: doc.name != "B")
        self.assertEqual(approvals._documents_user_can_open([(DOCTYPE, "A"), (DOCTYPE, "B")]),
                         {(DOCTYPE, "A")})

    def test_it_asks_about_the_user_named(self):
        asked = []
        self.patch(frappe, "has_permission",
                   lambda dt, ptype, doc=None, user=None, **k: asked.append(user) or True)
        approvals._documents_user_can_open([(DOCTYPE, "A")], user=OTHER)
        self.assertEqual(asked, [OTHER])

    def test_a_check_that_fails_shows_nothing(self):
        def broken(*a, **k):
            raise RuntimeError("boom")

        self.patch(frappe, "has_permission", broken)
        self.assertEqual(approvals._documents_user_can_open([(DOCTYPE, "A")]), set())


class TestFactsRespectFieldLevels(Patching):
    def test_a_field_above_my_level_is_not_read(self):
        fields = {
            "supplier_name": frappe._dict(fieldname="supplier_name", fieldtype="Data", permlevel=0),
            "grand_total": frappe._dict(fieldname="grand_total", fieldtype="Currency", permlevel=2),
        }
        meta = mock.MagicMock()
        meta.get_field.side_effect = fields.get
        meta.get_permlevel_access.return_value = [0]
        asked = []

        def get_all(doctype, filters=None, fields=None, **kwargs):
            if doctype == DOCTYPE:
                asked.extend(fields)
            return []

        self.patch(frappe, "session", frappe._dict(user=ME))
        self.patch(frappe, "get_meta", lambda dt: meta)
        self.patch(frappe, "get_all", get_all)
        approvals._doc_facts([(DOCTYPE, "PO-1")])
        self.assertIn("supplier_name", asked)
        self.assertNotIn("grand_total", asked)


class TestDocumentCompanies(Patching):
    """A master and its change request carry no company, so the page's company filter dropped them
    and "All companies (+N)" did not count them either."""

    def companies(self, facts, hooks):
        asked = []

        def resolver(doctype, names):
            asked.append((doctype, sorted(names)))
            answer = hooks(doctype, names)
            if isinstance(answer, Exception):
                raise answer
            return answer

        self.logged = []
        self.patch(frappe, "get_hooks", lambda hook=None, *a, **k:
                   ["app.resolver"] if hook == approvals.COMPANIES_HOOK else [])
        self.patch(frappe, "get_attr", lambda path: resolver)
        self.patch(frappe, "log_error", lambda *a, **k: self.logged.append(k.get("title")))
        self.asked = asked
        return approvals._document_companies(facts)

    def test_a_document_with_a_company_keeps_it_and_is_not_asked_about(self):
        found = self.companies({(DOCTYPE, "PO-1"): frappe._dict(company="Co")}, lambda d, n: {"PO-1": ["Other"]})
        self.assertEqual(found, {(DOCTYPE, "PO-1"): ["Co"]})
        self.assertEqual(self.asked, [])

    def test_a_master_gets_every_company_the_hook_names_once(self):
        facts = {("Supplier", "S-1"): frappe._dict(company=""), ("Supplier", "S-2"): frappe._dict(company="")}
        found = self.companies(facts, lambda d, n: {"S-1": ["Co", "Other", "Co", None]})
        self.assertEqual(found, {("Supplier", "S-1"): ["Co", "Other"], ("Supplier", "S-2"): []})
        self.assertEqual(self.asked, [("Supplier", ["S-1", "S-2"])])

    def test_no_opinion_leaves_the_document_to_every_company(self):
        found = self.companies({("Item", "I-1"): frappe._dict(company="")}, lambda d, n: None)
        self.assertEqual(found, {("Item", "I-1"): []})

    def test_a_broken_answer_is_logged_and_does_not_take_the_page_down(self):
        found = self.companies({("Item", "I-1"): frappe._dict(company="")}, lambda d, n: ValueError("boom"))
        self.assertEqual(found, {("Item", "I-1"): []})
        self.assertEqual(len(self.logged), 1)

    def test_a_row_i_may_not_open_does_not_say_its_companies(self):
        self.assertEqual(approvals._strip_document({"companies": ["Co"], "company": "Co"})["companies"], [])


class TestChainNamesOnlyThoseWhoCanOpen(Patching):
    def test_holders_without_access_are_not_named(self):
        def get_all(doctype, filters=None, fields=None, **kwargs):
            if doctype == "Has Role":
                return [frappe._dict(role="Approver", parent=u) for u in (ME, OTHER)]
            return [frappe._dict(name=u, full_name=u) for u in (ME, OTHER)]

        self.patch(frappe, "get_all", get_all)
        self.patch(notification_scope, "users_who_may_open", lambda doc, users: {ME} & set(users))
        holders = approvals._role_holders({"Approver"}, doc=FakeDoc(doctype=DOCTYPE, name="PO-1"))
        self.assertEqual([u["user"] for u in holders[0]["users"]], [ME])
        self.assertEqual(holders[0]["count"], 1)


# ─── Telling people ──────────────────────────────────────────────────────────

class TestForwardNeedsAccess(Patching):
    def forward(self, assigned_to, can_open):
        action = frappe._dict(
            name="ACT-1", reference_doctype=DOCTYPE, reference_name="PO-1", status="Closed",
            assigned_to=assigned_to,
            permitted_roles=[frappe._dict(approver_type="Role", approver="Approver")])
        self.patch(frappe, "session", frappe._dict(user=ME))
        self.patch(frappe, "get_roles", lambda *a: ["Approver"])
        self.patch(frappe, "get_doc", lambda *a, **k: action)
        self.patch(approvals, "_may_read", lambda *a, **k: can_open)
        action_engine.forward_workflow_action("ACT-1", OTHER)

    def test_a_role_holder_who_cannot_open_it_cannot_pass_it_on(self):
        with self.assertRaises(frappe.PermissionError):
            self.forward(assigned_to=None, can_open=False)

    def test_the_person_it_is_assigned_to_still_can(self):
        """So an approval stuck on somebody without access can be moved to somebody with it."""
        with self.assertRaises(frappe.ValidationError) as raised:
            self.forward(assigned_to=ME, can_open=False)
        # got past the access gate to the next check (this fixture's action is not Open)
        self.assertNotIsInstance(raised.exception, frappe.PermissionError)


class TestReturnedMailStaysInScope(Patching):
    def test_only_role_holders_who_can_open_are_written_to(self):
        adhoc = frappe._dict(name="ADHOC", is_adhoc=1, adhoc_for="ORIG", status="Open",
                             assigned_to=ME, reference_doctype=DOCTYPE, reference_name="PO-1",
                             workflow_state="Pending")
        sent = []
        db = mock.MagicMock()
        db.exists.return_value = True
        db.get_value.side_effect = lambda dt, name, field=None, **k: (
            None if dt == "PM Workflow Action" else name if field == "email" else name)

        self.patch(frappe, "session", frappe._dict(user=ME))
        self.patch(frappe, "get_roles", lambda *a: ["Approver"])
        self.patch(frappe, "db", db)
        self.patch(frappe, "get_doc",
                   lambda *a, **k: adhoc if a[0] == "PM Workflow Action" else FakeDoc(doctype=DOCTYPE, name="PO-1"))
        self.patch(frappe, "get_all", lambda *a, **k: [frappe._dict(approver="Approver")])
        self.patch(frappe, "sendmail", lambda **k: sent.extend(k["recipients"]))
        self.patch(frappe.utils, "get_url", lambda *a: "http://x")
        self.patch(frappe.utils, "escape_html", lambda t: t)
        self.patch(action_engine, "get_users_with_role", lambda role: [OTHER, "elsewhere@x.com"])
        self.patch(notification_scope, "role_recipients", lambda role, doc, exclude=(): {OTHER})
        action_engine.return_adhoc_to_originator("ADHOC")
        self.assertEqual(sent, [OTHER])


class TestReminders(Patching):
    def send(self, readable):
        sent = []
        action = frappe._dict(name="ACT-1", reference_doctype=DOCTYPE, reference_name="PO-1",
                              workflow_state="Pending", assigned_to=None)
        db = mock.MagicMock()
        db.get_value.side_effect = lambda dt, name, field: name

        self.patch(frappe, "db", db)
        self.patch(frappe.utils, "get_url", lambda *a: "http://x")
        self.patch(frappe.utils.user, "get_users_with_role", lambda role: [OTHER, ME])
        self.patch(frappe, "sendmail", lambda **k: sent.extend(k["recipients"]))
        self.patch(approver_away, "hand_to_substitutes", lambda holders, *a, **k: list(holders))
        self.patch(notification_scope, "users_who_may_open", lambda doc, users: set(users) & readable)
        permitted = {"ACT-1": [frappe._dict(approver_type="Role", approver="Approver")]}
        approvals._send_sla_email(action, permitted, frappe._dict(escalation_email=None), 5, False)
        return sent

    def test_a_reminder_reaches_only_holders_who_can_open(self):
        self.assertEqual(self.send({ME}), [ME])

    def test_nobody_able_nothing_sent(self):
        self.assertEqual(self.send(set()), [])


# ─── History says what was done ──────────────────────────────────────────────

class TestMoveComment(TestCase):
    def test_a_move_with_a_note(self):
        html = ("<div><strong style='c'>x Moved to</strong> <span style='c'>Rejected</span></div>"
                "<div><strong>Note:</strong> <em style='c'>wrong price</em></div>")
        self.assertEqual(inbox_rules.read_move_comment(html), ("Rejected", "wrong price"))

    def test_a_return_for_correction(self):
        html = ("<div><strong>x Returned for Correction</strong> <span>by Sara</span></div>"
                "<div><strong>x Reason:</strong> <em>attach the quote</em></div>")
        self.assertEqual(inbox_rules.read_move_comment(html),
                         ("Returned for correction", "attach the quote"))

    def test_a_withdrawal(self):
        html = "<div><strong>x Withdrawn</strong> <span>by A</span></div><div><em>typo</em></div>"
        self.assertEqual(inbox_rules.read_move_comment(html), ("Withdrawn", "typo"))

    def test_a_comment_that_is_not_a_move(self):
        self.assertEqual(inbox_rules.read_move_comment("Forwarded to <b>Sam</b>"), ("", ""))


class TestHistoryRows(Patching):
    def move(self, day, to, note="ok"):
        return frappe._dict(
            reference_doctype=DOCTYPE, reference_name="PO-1", owner=ME,
            creation=datetime.datetime(2026, 11, day),
            content="<strong>Moved to</strong> <span>%s</span><strong>Note:</strong> <em>%s</em>" % (to, note))

    def shape(self, readable, moves=None):
        row = frappe._dict(name="ACT-1", reference_doctype=DOCTYPE, reference_name="PO-1",
                           workflow_state="Pending", completed_by=ME, completed_by_role="Approver",
                           creation=datetime.datetime(2026, 11, 1),
                           modified=datetime.datetime(2026, 11, 1), for_submitter=OTHER, event_count=1)
        comments = moves or [self.move(3, "Approved")]

        def get_all(doctype, **kwargs):
            if doctype == DOCTYPE:
                return [frappe._dict(name="PO-1", workflow_state="Cancelled")]
            return comments if doctype == "Comment" else []

        meta = mock.MagicMock()
        meta.has_field.return_value = True
        self.patch(frappe, "get_all", get_all)
        self.patch(frappe, "get_meta", lambda dt: meta)
        self.patch(approvals, "_returns_among", lambda pairs: set())
        self.patch(approvals, "_documents_user_can_open",
                   lambda pairs, user=None: set(pairs) if readable else set())
        self.patch(approvals, "_doc_facts", lambda pairs: {
            (DOCTYPE, "PO-1"): frappe._dict(party="Secret Supplier", amount=900.0, currency="BHD")})
        self.patch(approvals, "_format_amount", lambda a, c: "%s %s" % (c, a) if a else "")
        return approvals._shape_history([row])[0]

    def test_it_says_what_happened_to_what_and_when(self):
        row = self.shape(readable=True)
        self.assertEqual((row["outcome"], row["note"]), ("Approved", "ok"))
        self.assertEqual((row["party"], row["amount_display"]), ("Secret Supplier", "BHD 900.0"))
        # dated when it was done, not when it arrived on the desk
        self.assertIn("2026-11-03", row["date"])

    def test_nothing_about_a_document_i_may_no_longer_open(self):
        row = self.shape(readable=False)
        self.assertEqual((row["party"], row["amount_display"], row["note"]), ("", "", ""))
        # nor where it has got to since
        self.assertEqual(row["current_state"], "")

    def test_the_result_is_that_of_the_step_in_the_row(self):
        """I moved it twice: the row for the earlier step must not show the later result."""
        row = self.shape(readable=True, moves=[self.move(2, "Checked", "first"),
                                               self.move(5, "Approved", "second")])
        self.assertEqual((row["outcome"], row["note"]), ("Checked", "first"))
        self.assertIn("2026-11-02", row["date"])

    def test_an_earlier_move_is_not_the_result_of_a_later_step(self):
        earlier = self.move(1, "Sent")
        earlier.creation = datetime.datetime(2026, 10, 20)
        row = self.shape(readable=True, moves=[earlier, self.move(4, "Approved")])
        self.assertEqual(row["outcome"], "Approved")

    def test_where_it_is_now(self):
        self.assertEqual(self.shape(readable=True)["current_state"], "Cancelled")


class TestClosingARowDatesIt(Patching):
    def test_completion_stamps_modified(self):
        written = []

        class Builder:
            def set(self, field, value):
                written.append(field)
                return self

            def where(self, *a):
                return self

            def run(self, *a, **k):
                return None

        table = mock.MagicMock()
        table.modified = "modified"
        self.patch(action_engine, "DocType", lambda name: table)
        self.patch(frappe, "qb", mock.MagicMock(**{"update.return_value": Builder()}))
        self.patch(frappe, "session", frappe._dict(user=ME))
        self.patch(action_engine, "now_datetime", datetime.datetime.now)
        action_engine.update_completed_workflow_actions_using_role(
            ME, [frappe._dict(name="ACT-1", approver_type="Role", approver="Approver")])
        self.assertIn("modified", written)


# ─── Documents waiting with no action row ────────────────────────────────────

class TestStranded(Patching):
    def tables(self, open_for=()):
        def get_all(doctype, filters=None, fields=None, pluck=None, **kwargs):
            if doctype == "PM Workflow":
                return [frappe._dict(name="WF", document_type=DOCTYPE,
                                     workflow_state_field="workflow_state")]
            if doctype == "PM Workflow Document State":
                return [frappe._dict(state=s, doc_status=d) for s, d in
                        (("Draft", "0"), ("Pending", "0"), ("Approved", "1"), ("Rejected", "0"))]
            if doctype == "PM Workflow Transition":
                return [frappe._dict(state=s, action=a, is_return_for_correction=0) for s, a in
                        (("Draft", "Send for Approval"), ("Pending", "Approve"), ("Pending", "Reject"),
                         ("Approved", "Send for Approval"), ("Rejected", "Send for Approval"))]
            if doctype == "PM Workflow Action":
                return list(open_for)
            self.asked = filters
            return [frappe._dict(name=n, owner=ME, state="Pending",
                                 creation=datetime.datetime.now()) for n in ("PO-1", "PO-2")]

        self.patch(frappe, "get_all", get_all)
        self.patch(approval_requests, "sent_back_states", lambda: {DOCTYPE: {"Rejected"}})

    def test_only_states_an_approver_decides_in_are_searched(self):
        self.tables()
        approval_requests.stranded_documents()
        self.assertEqual(list(self.asked["workflow_state"][1]), ["Pending"])

    def test_a_document_with_an_open_row_is_not_stranded(self):
        self.tables(open_for=["PO-1"])
        self.assertEqual([d.name for d in approval_requests.stranded_documents()], ["PO-2"])

    def test_healing_creates_rows_only_where_somebody_could_act(self):
        self.tables()
        created = []
        self.patch(frappe, "get_doc", lambda dt, name: FakeDoc(doctype=dt, name=name, owner=ME))
        self.patch(action_engine, "get_next_possible_transitions",
                   lambda wf, state, doc: [transition(state, "Approve", "Approved")]
                   if doc.name == "PO-1" else [])
        self.patch(action_engine, "_resolve_transition_assignments",
                   lambda *a: [("Role", "Approver", None, None)])
        self.patch(action_engine, "create_workflow_actions_for_assignments",
                   lambda assignments, doc, priority="Medium": created.append(doc.name))
        result = approval_requests.heal_stranded_approvals()
        self.assertEqual(created, ["PO-1"])
        self.assertEqual(result["restored"], [(DOCTYPE, "PO-1")])
        self.assertEqual(result["no_transition"], [(DOCTYPE, "PO-2")])


# ─── A workflow that opens at its approval step ──────────────────────────────
# Found on live (December 2026): a Master Change Request is raised already "Pending", left only by
# Approve / Reject. My Requests took every action at a workflow's first state for an unsent draft,
# so the requester's pending requests were on neither My Requests nor Sent Back; the stuck digest
# and the stranded search skipped them the same way.

MCR = "SF Master Change Request"


def workflow_doc(states, transitions):
    return FakeDoc(
        states=[frappe._dict(state=s, doc_status=d) for s, d in states],
        transitions=[frappe._dict(state=s, action=a, is_return_for_correction=r) for s, a, r in transitions],
    )


OPENS_AT_APPROVAL = workflow_doc(
    (("Pending", "0"), ("Approved", "0"), ("Rejected", "0"), ("Withdrawn", "0")),
    (("Pending", "Approve", 0), ("Pending", "Reject", 0)),
)
OPENS_AT_DRAFT = workflow_doc(
    (("Draft", "0"), ("Pending", "0"), ("Approved", "1"), ("Rejected", "0")),
    (("Draft", "Send for Approval", 0), ("Pending", "Approve", 0), ("Pending", "Reject", 0),
     ("Rejected", "Send for Approval", 0)),
)
OPENS_AT_REVIEW = workflow_doc(
    (("Review", "0"), ("Approved", "0"), ("Returned", "0")),
    (("Review", "Send Back", 1), ("Review", "Accept", 0), ("Returned", "Send for Review", 0)),
)


def action(name, doctype, docname, state, submitter=ME):
    return frappe._dict(name=name, reference_doctype=doctype, reference_name=docname, status="Open",
                        workflow_state=state, assigned_to=None, for_submitter=submitter,
                        creation=datetime.datetime.now(), priority="Medium", is_adhoc=0, adhoc_for=None)


class FirstStateCase(Patching):
    """Whatever the workflow's shape, a document somebody raised that is still in flight is on My
    Requests (waiting on an approver) or Sent Back (with them to correct). A draft never sent is on
    neither."""

    WORKFLOWS = {MCR: ("Master Change Approval", OPENS_AT_APPROVAL), DOCTYPE: ("PO Approval", OPENS_AT_DRAFT),
                 "Quality Inspection": ("QI Review", OPENS_AT_REVIEW)}

    def setUp(self):
        super().setUp()
        # the per-request caches live on frappe.local
        self.patch(frappe, "local", frappe._dict(flags=frappe._dict(), message_log=[]))
        self.patch(frappe, "session", frappe._dict(user=ME))
        self.patch(frappe, "get_cached_doc",
                   lambda dt, name: {wf: doc for wf, doc in self.WORKFLOWS.values()}[name])
        self.actions = []
        self.patch(frappe, "get_all", self.get_all)
        self.patch(approval_requests, "sent_back_states",
                   lambda: {MCR: {"Rejected"}, DOCTYPE: {"Rejected"}, "Quality Inspection": {"Returned"}})

    def get_all(self, doctype, filters=None, pluck=None, **kwargs):
        if doctype == "PM Workflow":
            return [self.WORKFLOWS[filters["document_type"]][0]] if filters["document_type"] in self.WORKFLOWS else []
        if doctype == "PM Workflow Action":
            return list(self.actions)
        return []


class TestFirstStateWithItsAuthor(FirstStateCase):
    def test_a_workflow_that_opens_at_its_approval_step_waits_on_an_approver(self):
        self.assertFalse(approval_requests._with_its_author(MCR, "MCR-1", "Pending"))

    def test_a_draft_first_state_is_with_its_author(self):
        self.assertTrue(approval_requests._with_its_author(DOCTYPE, "PO-1", "Draft"))
        self.assertFalse(approval_requests._with_its_author(DOCTYPE, "PO-1", "Pending"))

    def test_a_return_leaving_the_first_state_makes_it_an_approval_step(self):
        self.assertFalse(approval_requests._with_its_author("Quality Inspection", "QI-1", "Review"))

    def test_a_document_with_no_workflow_is_not_called_a_draft(self):
        self.assertFalse(approval_requests._with_its_author("Item", "I-1", "Draft"))


class TestMyRequestsWhateverTheShape(FirstStateCase):
    def setUp(self):
        super().setUp()
        self.actions = [
            action("A1", MCR, "MCR-1", "Pending"),          # raised straight into its approval step
            action("A2", DOCTYPE, "PO-1", "Draft"),         # a draft nobody has sent
            action("A3", DOCTYPE, "PO-2", "Pending"),       # sent, waiting on its approver
            action("A4", "Quality Inspection", "QI-1", "Review"),
        ]
        facts = {(a.reference_doctype, a.reference_name): frappe._dict(
            owner=ME, creation=datetime.datetime.now(), docstatus=0) for a in self.actions}
        self.patch(approval_requests, "_hidden_doctypes", lambda: [])
        self.patch(approval_requests, "_has_active_workflow", lambda dt: True)
        self.patch(approval_requests, "_only_pending_docs", lambda a: a)
        self.patch(approval_requests, "_doc_facts", lambda pairs: facts)
        self.patch(approval_requests, "_documents_user_can_open", lambda pairs: set(pairs))
        self.patch(approval_requests, "_stranded_requests", lambda *a: [])
        self.patch(approval_requests, "pictures_for", lambda acts, permitted: {
            a.name: {"people": [OTHER], "roles": [], "eligible": True} for a in acts})
        self.patch(approval_requests, "_returns_among", lambda pairs: set())
        self.patch(approval_requests, "_recent_reminders", lambda pairs: set())
        self.patch(approval_requests, "_full_names", lambda users: {u: u for u in users if u})
        self.patch(approval_requests, "describe_picture", lambda picture, names=None: "")
        self.patch(approval_requests, "_format_amount", lambda a, c: "")
        self.patch(approval_requests, "_safe_slug", lambda dt: dt)
        self.patch(approval_requests, "transaction_label", lambda dt, is_return=False: dt)
        self.patch(approval_requests, "transaction_filter_value", lambda dt, is_return=False: dt)

    def test_a_request_raised_into_its_approval_step_is_listed_and_counted(self):
        listed = [r["docname"] for r in approval_requests.get_my_requests()]
        counted = [r["docname"] for r in approval_requests.get_my_requests(light=1)]
        self.assertEqual(sorted(listed), ["MCR-1", "PO-2", "QI-1"])
        self.assertEqual(sorted(counted), ["MCR-1", "PO-2", "QI-1"])

    def test_nothing_offers_to_withdraw_it_to_where_it_already_is(self):
        rows = {r["docname"]: r for r in approval_requests.get_my_requests()}
        self.assertFalse(rows["MCR-1"]["can_withdraw"])
        self.assertTrue(rows["PO-2"]["can_withdraw"])


class TestStuckDigestWhateverTheShape(FirstStateCase):
    def test_a_stuck_request_at_its_first_approval_step_is_reported(self):
        self.actions = [action("A1", MCR, "MCR-1", "Pending"), action("A2", DOCTYPE, "PO-1", "Draft")]
        base = self.get_all

        def get_all(doctype, filters=None, pluck=None, **kwargs):
            if doctype in ("Has Role", "User"):
                return ["sm@x.com"]
            return base(doctype, filters=filters, pluck=pluck, **kwargs)

        told = []
        self.patch(frappe, "get_all", get_all)
        self.patch(frappe, "db", mock.MagicMock(**{"table_exists.return_value": True}))
        self.patch(approval_requests, "_only_pending_docs", lambda a: a)
        self.patch(approval_requests, "_has_active_workflow", lambda dt: True)
        self.patch(approval_requests, "pictures_for", lambda acts, permitted: {
            a.name: {"people": [], "roles": [], "eligible": False} for a in acts})
        self.patch(approval_requests, "stranded_documents", lambda *a, **k: [])
        self.patch(approval_requests, "_safe_slug", lambda dt: dt)
        self.patch(approval_requests, "get_url", lambda path: path)
        self.patch(approval_requests, "escape_html", lambda text: text)
        self.patch(approval_requests, "_notify_users",
                   lambda users, subject, message, doc, from_user: told.append(message))
        approval_requests.flag_stuck_approvals()
        self.assertEqual(len(told), 1)
        self.assertIn("MCR-1", told[0])
        self.assertNotIn("PO-1", told[0])


class TestStrandedAtAnApprovalFirstState(Patching):
    def test_the_first_state_is_searched_when_an_approver_decides_there(self):
        asked = {}

        def get_all(doctype, filters=None, fields=None, pluck=None, **kwargs):
            if doctype == "PM Workflow":
                return [frappe._dict(name="MCA", document_type=MCR, workflow_state_field="status")]
            if doctype == "PM Workflow Document State":
                return OPENS_AT_APPROVAL.states
            if doctype == "PM Workflow Transition":
                return OPENS_AT_APPROVAL.transitions
            if doctype == "PM Workflow Action":
                return []
            asked.update(filters)
            return [frappe._dict(name="MCR-1", owner=ME, state="Pending", creation=datetime.datetime.now())]

        self.patch(frappe, "get_all", get_all)
        self.patch(approval_requests, "sent_back_states", lambda: {MCR: {"Rejected"}})
        found = approval_requests.stranded_documents()
        self.assertEqual(list(asked["status"][1]), ["Pending"])
        self.assertEqual([d.name for d in found], ["MCR-1"])


class TestActingForSomebodyIsRecorded(Patching):
    def note(self, roles, covered):
        self.patch(frappe, "get_roles", lambda *a: roles)
        self.patch(frappe, "get_cached_value", lambda *a: "Sara Ali")
        self.patch(approver_away, "covering_for_doc", lambda *a: covered)
        return engine_workflow._behalf_note(
            ME, frappe._dict(approver_type="Role", allowed="Approver"), FakeDoc(name="PO-1"))

    def test_a_substitute_is_recorded(self):
        self.assertIn("Sara Ali", self.note([], OTHER))

    def test_an_approver_in_their_own_right_is_not(self):
        self.assertEqual(self.note(["Approver"], OTHER), "")


# ─── A reject from the document form says why ────────────────────────────────

class Moved(Exception):
    """The engine got as far as writing the new state."""


class TestReasonOnTheForm(Patching):
    def apply(self, action, **kwargs):
        doc = FakeDoc(doctype=DOCTYPE, name="PO-1", workflow_state="Pending",
                      load_from_db=lambda: None, set=mock.MagicMock(side_effect=Moved))
        self.patch(frappe, "session", frappe._dict(user=ME))
        self.patch(frappe, "parse_json", lambda value: value)
        self.patch(frappe, "get_doc", lambda *a, **k: doc)
        self.patch(engine_workflow, "get_workflow",
                   lambda *a, **k: frappe._dict(name="WF", workflow_state_field="workflow_state"))
        self.patch(engine_workflow, "get_open_return_adhoc_action", lambda *a: None)
        self.patch(engine_workflow, "get_transitions",
                   lambda *a, **k: [transition("Pending", "Approve", "Approved"),
                                    transition("Pending", "Reject", "Rejected")])
        self.patch(engine_workflow, "has_approval_access", lambda *a: True)
        engine_workflow.apply_workflow(doc, action, **kwargs)

    def test_the_form_cannot_reject_without_a_reason(self):
        with self.assertRaises(frappe.ValidationError):
            self.apply("Reject", comment="   ", enforce_reason=1)

    def test_a_reason_lets_the_reject_through(self):
        with self.assertRaises(Moved):
            self.apply("Reject", comment="Wrong supplier", enforce_reason=1)

    def test_an_approval_needs_none(self):
        with self.assertRaises(Moved):
            self.apply("Approve", enforce_reason=1)

    def test_routes_with_nowhere_to_type_one_are_left_alone(self):
        with self.assertRaises(Moved):
            self.apply("Reject")

    def test_the_form_is_told_which_actions_need_one(self):
        doc = FakeDoc(doctype=DOCTYPE, name="PO-1", workflow_state="Pending", docstatus=0,
                      is_new=lambda: False)
        workflow_doc = frappe._dict(name="WF", workflow_state_field="workflow_state",
                                    states=[], transitions=[])
        self.patch(frappe, "session", frappe._dict(user=ME))
        self.patch(frappe, "get_doc", lambda *a, **k: workflow_doc)
        self.patch(engine_workflow, "get_allowed_transitions_for_user",
                   lambda *a: [transition("Pending", "Approve", "Approved"),
                               transition("Pending", "Reject", "Rejected")])
        self.patch(engine_workflow, "is_transition_condition_satisfied", lambda *a: True)
        offered = engine_workflow.get_transitions(doc, "WF")
        self.assertEqual({t.action: t.get("requires_comment") for t in offered},
                         {"Approve": False, "Reject": True})


# ─── The form says when nobody has been asked ────────────────────────────────

class TestFormWarnsWhenNoApprovalIsOpen(Patching):
    def banner(self, stranded, hidden=()):
        self.looked_for = None

        def stranded_documents(**kwargs):
            self.looked_for = kwargs
            return [frappe._dict(name="PO-1", state="Pending")] if stranded else []

        self.patch(frappe, "has_permission", lambda *a, **k: True)
        self.patch(frappe, "db", mock.MagicMock(**{"get_value.return_value": None}))
        self.patch(approval_requests, "stranded_documents", stranded_documents)
        self.patch(approvals, "_hidden_doctypes", lambda: list(hidden))
        return engine_workflow.get_pending_workflow_action(DOCTYPE, "PO-1")

    def test_a_document_waiting_with_no_approval_row_says_so(self):
        answer = self.banner(stranded=True)
        self.assertEqual((answer["stranded"], answer["workflow_state"]), (1, "Pending"))
        self.assertEqual(self.looked_for, {"doctype": DOCTYPE, "names": ["PO-1"]})

    def test_a_document_that_is_not_waiting_has_no_banner(self):
        self.assertIsNone(self.banner(stranded=False))

    def test_a_type_kept_off_the_approvals_page_is_not_flagged(self):
        self.assertIsNone(self.banner(stranded=True, hidden=[DOCTYPE]))


class TestStrandedForOneDocument(Patching):
    def search(self, **kwargs):
        searched = []

        def get_all(doctype, filters=None, fields=None, pluck=None, **extra):
            if doctype == "PM Workflow":
                return [frappe._dict(name=n, document_type=d, workflow_state_field="workflow_state")
                        for n, d in (("WF", DOCTYPE), ("SI", "Sales Invoice"))]
            if doctype == "PM Workflow Document State":
                return [frappe._dict(state="Draft", doc_status="0"),
                        frappe._dict(state="Pending", doc_status="0")]
            if doctype == "PM Workflow Transition":
                return [frappe._dict(state="Pending", action="Approve", is_return_for_correction=0)]
            if doctype == "PM Workflow Action":
                return []
            searched.append((doctype, filters.get("name")))
            return []

        self.patch(frappe, "get_all", get_all)
        self.patch(approval_requests, "sent_back_states", lambda: {})
        approval_requests.stranded_documents(**kwargs)
        return searched

    def test_only_that_document_of_that_type_is_looked_up(self):
        self.assertEqual(self.search(doctype=DOCTYPE, names=["PO-1"]),
                         [(DOCTYPE, ["in", ["PO-1"]])])


# ─── Reassigning needs sight of the document ─────────────────────────────────

class TestReassignNeedsSight(Patching):
    def test_somebody_who_cannot_open_it_is_refused_before_anything_is_read(self):
        db = mock.MagicMock()
        db.exists.return_value = True
        self.patch(frappe, "db", db)
        self.patch(frappe, "get_roles", lambda *a: ["HR Manager"])
        self.patch(frappe, "has_permission", lambda *a, **k: False)
        with self.assertRaises(frappe.PermissionError):
            engine_workflow.reassign_workflow_approver(DOCTYPE, "PO-1", OTHER)
        db.get_value.assert_not_called()
