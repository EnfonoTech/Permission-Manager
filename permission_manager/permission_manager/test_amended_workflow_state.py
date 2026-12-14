# permission_manager/permission_manager/test_amended_workflow_state.py
"""An amendment must start its approval at the draft state, not at the original's final one.

Amending copies the cancelled document's workflow state (frappe's copy_doc ignores no_copy when it
amends), so a Purchase Invoice amended after approval arrived as a draft at "Approved": no
workflow actions for anyone and ERPNext's own Submit button left on the form.

Nothing here writes: the workflow and the document are built in memory.
"""

import unittest
from unittest.mock import patch

import frappe

from permission_manager.permission_manager import workflow as W

DOCTYPE = "Purchase Invoice"


def _workflow(states):
    return frappe._dict(
        name="Test Approval",
        workflow_state_field="workflow_state",
        states=[frappe._dict(state=s, doc_status=d) for s, d in states],
    )


APPROVAL = _workflow([("Draft", "0"), ("Pending", "0"), ("Approved", "1"), ("Rejected", "0")])
# Shaped like Sales Order Cancellation: it governs submitted documents only.
CANCELLATION = _workflow([("Submitted", "1"), ("Cancellation Requested", "1"), ("Cancelled", "2")])


class _Meta:
    def __init__(self, fields):
        self.fields = set(fields)

    def has_field(self, fieldname):
        return fieldname in self.fields


class _Doc(frappe._dict):
    """Enough of a Document for the hook: doctype, get/set and meta.has_field."""

    def __init__(self, fields=("workflow_state",), **values):
        super().__init__(doctype=DOCTYPE, docstatus=0, **values)
        self.meta = _Meta(fields)

    def set(self, key, value):
        self[key] = value


def _run(doc, workflow=APPROVAL, routed=(DOCTYPE,)):
    with patch.object(W, "_get_active_workflow_doctypes", return_value=set(routed)), patch.object(
        W, "get_workflow", return_value=workflow
    ):
        W.reset_inherited_state(doc)
    return doc.get("workflow_state")


class TestAmendedWorkflowState(unittest.TestCase):
    def test_an_amendment_copied_at_approved_starts_at_draft(self):
        """The regression: 30020000014-1 was a draft at Approved."""
        doc = _Doc(amended_from="30020000014", workflow_state="Approved")
        self.assertEqual(_run(doc), "Draft")

    def test_an_amendment_restarts_even_from_a_draft_state(self):
        doc = _Doc(amended_from="30020000014", workflow_state="Pending")
        self.assertEqual(_run(doc), "Draft")

    def test_an_amendment_already_at_draft_is_left_alone(self):
        doc = _Doc(amended_from="30020000014", workflow_state="Draft")
        self.assertEqual(_run(doc), "Draft")

    def test_a_new_draft_set_to_a_draft_state_on_purpose_keeps_it(self):
        doc = _Doc(workflow_state="Pending")
        self.assertEqual(_run(doc), "Pending")

    def test_a_new_draft_carrying_a_submitting_state_is_reset(self):
        doc = _Doc(workflow_state="Approved")
        self.assertEqual(_run(doc), "Draft")

    def test_a_state_the_workflow_does_not_know_is_left_alone_on_a_new_draft(self):
        doc = _Doc(workflow_state="Something Else")
        self.assertEqual(_run(doc), "Something Else")

    def test_a_blank_state_is_left_to_the_engine(self):
        doc = _Doc(amended_from="30020000014", workflow_state=None)
        self.assertIsNone(_run(doc))

    def test_a_document_inserted_submitted_is_not_touched(self):
        doc = _Doc(amended_from="30020000014", workflow_state="Approved")
        doc.docstatus = 1
        self.assertEqual(_run(doc), "Approved")

    def test_a_doctype_no_workflow_routes_is_not_touched(self):
        doc = _Doc(amended_from="30020000014", workflow_state="Approved")
        self.assertEqual(_run(doc, routed=()), "Approved")

    def test_no_workflow_for_this_document_is_not_touched(self):
        doc = _Doc(amended_from="30020000014", workflow_state="Approved")
        self.assertEqual(_run(doc, workflow=None), "Approved")

    def test_a_workflow_without_a_draft_state_is_not_touched(self):
        doc = _Doc(amended_from="SAL-ORD-2026-00001", workflow_state="Cancelled")
        self.assertEqual(_run(doc, workflow=CANCELLATION), "Cancelled")

    def test_a_doctype_without_the_state_field_is_not_touched(self):
        doc = _Doc(fields=(), amended_from="30020000014", workflow_state="Approved")
        self.assertEqual(_run(doc), "Approved")


class TestHookIsRegistered(unittest.TestCase):
    def test_before_insert_on_every_doctype(self):
        from permission_manager import hooks

        self.assertIn(
            "permission_manager.permission_manager.workflow.reset_inherited_state",
            hooks.doc_events["*"]["before_insert"],
        )
