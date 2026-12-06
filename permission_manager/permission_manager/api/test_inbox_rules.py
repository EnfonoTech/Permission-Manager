# permission_manager/permission_manager/api/test_inbox_rules.py
"""The approvals page's rules, without a site: which action a bulk run presses, when a reason is
owed, when the engine will refuse the person who raised the document, and which heading a row
sits under."""

from unittest import TestCase

from permission_manager.permission_manager.api.approval_outcome import outcome_kind
from permission_manager.permission_manager.api.inbox_rules import (
    ACKNOWLEDGEMENT,
    APPROVAL,
    DECISION,
    categorize,
    is_approve_action,
    is_reject_action,
    pick_bulk_actions,
    requires_comment,
    self_approval_blocked,
)


class TestBulkActionIsChosenByMeaning(TestCase):
    def test_reject_is_reject_even_when_query_sits_second(self):
        """The old page pressed available_actions[1] -- "Query" on Approve, Query, Reject."""
        picks = pick_bulk_actions(["Approve", "Query", "Reject"], {})
        self.assertEqual(picks, {"approve": "Approve", "reject": "Reject"})

    def test_cancel_is_never_a_bulk_reject(self):
        """At a cancellation-request state "Cancel" grants the request."""
        self.assertEqual(pick_bulk_actions(["Cancel", "Keep"], {})["reject"], "")
        self.assertFalse(is_reject_action("Cancel"))

    def test_no_matching_action_means_the_row_is_left_out(self):
        self.assertEqual(pick_bulk_actions(["Query", "Escalate"], {}), {"approve": "", "reject": ""})

    def test_a_blocked_action_is_never_pressed(self):
        meta = {"Approve": {"self_blocked": True}, "Reject": {"attachment_missing": True}}
        self.assertEqual(pick_bulk_actions(["Approve", "Reject"], meta), {"approve": "", "reject": ""})

    def test_return_for_correction_is_the_reject_when_there_is_no_reject(self):
        meta = {"Send Back": {"is_return": True}}
        self.assertEqual(pick_bulk_actions(["Approve", "Send Back"], meta)["reject"], "Send Back")

    def test_words_are_whole_words(self):
        self.assertTrue(is_approve_action("Approve & Forward"))
        self.assertFalse(is_approve_action("Reject, Approve Later"))
        self.assertFalse(is_approve_action("Disapprove"))


class TestReasonRequired(TestCase):
    def test_reject_and_return_owe_a_reason(self):
        for action in ("Reject", "Decline", "Return to Purchaser"):
            with self.subTest(action=action):
                self.assertTrue(requires_comment(action, {}))

    def test_approve_does_not_unless_the_transition_says_so(self):
        self.assertFalse(requires_comment("Approve", {}))
        self.assertTrue(requires_comment("Approve", {"require_comment": 1}))
        self.assertTrue(requires_comment("Send Back", {"is_return_for_correction": 1}))

    def test_granting_a_cancellation_needs_no_reason(self):
        self.assertFalse(requires_comment("Cancel", {}))


class TestSelfApproval(TestCase):
    def test_mirrors_the_engine(self):
        t = {"allow_self_approval": 0}
        self.assertTrue(self_approval_blocked(t, "a@x.com", "a@x.com"))
        self.assertFalse(self_approval_blocked(t, "b@x.com", "a@x.com"))
        self.assertFalse(self_approval_blocked({"allow_self_approval": 1}, "a@x.com", "a@x.com"))
        self.assertFalse(self_approval_blocked(t, "Administrator", "Administrator"))


class TestCategories(TestCase):
    def test_ready_is_not_read(self):
        """A substring test put "Ready to pay" under Acknowledgement."""
        self.assertEqual(categorize("Ready to pay", ["Pay"]), DECISION)

    def test_existing_meanings_hold(self):
        self.assertEqual(categorize("Pending Approval", ["Approve", "Reject"]), APPROVAL)
        self.assertEqual(categorize("In Transit", ["Accept"]), ACKNOWLEDGEMENT)
        self.assertEqual(categorize("Goods Received", ["Close"]), ACKNOWLEDGEMENT)
        self.assertEqual(categorize("Awaiting Authorisation", ["Go"]), APPROVAL)
        self.assertEqual(categorize("Waiting", ["Decide"]), DECISION)


class TestOutcomeKind(TestCase):
    def _state(self, name):
        class S:
            state = name
        return S()

    def test_kinds(self):
        self.assertEqual(outcome_kind("Reject", self._state("Rejected"), 0, 0, set()), "rejected")
        self.assertEqual(outcome_kind("Send Back", self._state("Draft"), 0, 0, {"Draft"}), "rejected")
        self.assertEqual(outcome_kind("Approve", self._state("Approved"), 0, 1, set()), "approved")
        self.assertEqual(outcome_kind("Cancel", self._state("Cancelled"), 1, 2, set()), "cancelled")
        self.assertEqual(outcome_kind("Approve", self._state("Pending L2"), 0, 0, set()), "moved")
