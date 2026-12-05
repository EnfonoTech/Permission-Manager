"""Tests for the PM Workflow visual builder API and the per-state automation it edits.

Every workflow made here is inactive, so nothing on the site routes through it, and it is
built on a doctype that already carries a `workflow_state` field, so saving it never adds a
Custom Field (DDL would commit the transaction the test rolls back).
"""

import json
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from permission_manager.permission_manager.api import workflow_automation as auto
from permission_manager.permission_manager.api import workflow_builder as wb

STATES = ("PMB Draft", "PMB Pending", "PMB Approved", "PMB Rejected", "PMB Orphan")
ACTIONS = ("PMB Send", "PMB Approve", "PMB Reject")


def _routed_doctype():
	"""A doctype that already has a workflow_state field."""
	for dt in ["Journal Entry", *frappe.get_all("PM Workflow", pluck="document_type")]:
		if frappe.db.exists("DocType", dt) and frappe.get_meta(dt).has_field("workflow_state"):
			return dt
	return None


def _ensure_masters():
	for s in STATES:
		if not frappe.db.exists("Workflow State", s):
			frappe.get_doc({"doctype": "Workflow State", "workflow_state_name": s}).insert(ignore_permissions=True)
	for a in ACTIONS:
		if not frappe.db.exists("Workflow Action Master", a):
			frappe.get_doc({"doctype": "Workflow Action Master", "workflow_action_name": a}).insert(
				ignore_permissions=True
			)


def _row(state, action, next_state, allowed, **extra):
	return {
		"state": state,
		"action": action,
		"next_state": next_state,
		"approver_type": "Role",
		"allowed": allowed,
		"allow_self_approval": 1,
		**extra,
	}


def make_workflow(doctype, name=None, **extra):
	editor = {"edit_permission_type": "Role", "allow_edit": "System Manager"}
	doc = frappe.get_doc(
		{
			"doctype": "PM Workflow",
			"workflow_name": name or f"_Test PMB {frappe.generate_hash(length=6)}",
			"document_type": doctype,
			"is_active": 0,
			"workflow_state_field": "workflow_state",
			"reminder_after_days": 5,
			"escalate_after_days": 9,
			"escalation_email": "wf-escalation@example.com",
			"states": [
				{"state": "PMB Draft", "doc_status": "0", **editor},
				{"state": "PMB Pending", "doc_status": "0", **editor},
				{"state": "PMB Approved", "doc_status": "1", **editor},
				{"state": "PMB Rejected", "doc_status": "0", **editor},
			],
			"transitions": [
				_row("PMB Draft", "PMB Send", "PMB Pending", "System Manager"),
				_row("PMB Pending", "PMB Approve", "PMB Approved", "Accounts Manager", condition="doc.docstatus == 1"),
				_row("PMB Pending", "PMB Approve", "PMB Approved", "System Manager", is_generated=1),
				_row("PMB Pending", "PMB Reject", "PMB Rejected", "Accounts Manager"),
				_row("PMB Rejected", "PMB Send", "PMB Pending", "System Manager"),
			],
			**extra,
		}
	)
	doc.flags.skip_default_state_stamp = True
	doc.insert(ignore_permissions=True)
	return doc


def payload_of(data):
	return {
		"modified": data["modified"],
		"header": data["header"],
		"states": [dict(s) for s in data["states"]],
		"transitions": [dict(t) for t in data["transitions"]],
		"layout": {"positions": {s["state"]: {"x": 10 * i, "y": 5} for i, s in enumerate(data["states"])}},
	}


class TestWorkflowBuilder(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.doctype = _routed_doctype()
		if cls.doctype:
			_ensure_masters()

	def setUp(self):
		if not self.doctype:
			self.skipTest("no doctype with a workflow_state field on this site")
		frappe.set_user("Administrator")
		self.wf = make_workflow(self.doctype)

	def tearDown(self):
		if getattr(self, "wf", None):
			frappe.clear_document_cache("PM Workflow", self.wf.name)

	# ── load ──

	def test_builder_data_carries_rows_layout_and_fields(self):
		data = wb.get_builder_data(self.wf.name)
		self.assertEqual([s["state"] for s in data["states"]], ["PMB Draft", "PMB Pending", "PMB Approved", "PMB Rejected"])
		self.assertEqual(len(data["transitions"]), 5)
		self.assertTrue(data["can_write"])
		self.assertEqual(data["layout"], {})
		fields = {f["fieldname"] for f in data["doc_fields"]}
		self.assertIn("owner", fields)
		self.assertIn("docstatus", fields)
		self.assertTrue(all(t.get("name") for t in data["transitions"]))

	def test_frappe_builder_layout_is_ignored(self):
		self.assertEqual(wb._parse_layout(json.dumps([{"id": "1", "type": "state"}])), {})
		self.assertEqual(wb._parse_layout("not json"), {})
		parsed = wb._parse_layout(json.dumps({"builder": "pm", "positions": {"A": {"x": 1, "y": 2}}}))
		self.assertEqual(parsed["positions"], {"A": {"x": 1.0, "y": 2.0}})

	# ── save ──

	def test_save_round_trip_keeps_generated_rows_as_stored(self):
		data = wb.get_builder_data(self.wf.name)
		payload = payload_of(data)
		for t in payload["transitions"]:
			if t["is_generated"]:
				t["allowed"] = "Accounts User"  # must be ignored
				t["condition"] = "doc.docstatus == 2"
			elif t["action"] == "PMB Reject":
				t["require_comment"] = 1
		payload["header"]["reminder_after_days"] = 4

		result = wb.save_builder(self.wf.name, payload)

		doc = frappe.get_doc("PM Workflow", self.wf.name)
		generated = [t for t in doc.transitions if t.is_generated]
		self.assertEqual(len(generated), 1)
		self.assertEqual(generated[0].allowed, "System Manager")
		self.assertFalse(generated[0].condition)
		reject = next(t for t in doc.transitions if t.action == "PMB Reject")
		self.assertEqual(reject.require_comment, 1)
		self.assertEqual(doc.reminder_after_days, 4)
		self.assertEqual(json.loads(doc.workflow_data)["positions"]["PMB Pending"], {"x": 10.0, "y": 5.0})
		self.assertEqual(result["modified"], str(doc.modified))
		# row identity is kept, so Version shows edits rather than delete + insert
		self.assertEqual({t["name"] for t in data["transitions"]}, {t.name for t in doc.transitions})

	def test_save_refuses_to_drop_a_generated_row(self):
		payload = payload_of(wb.get_builder_data(self.wf.name))
		payload["transitions"] = [t for t in payload["transitions"] if not t["is_generated"]]
		with self.assertRaises(frappe.ValidationError):
			wb.save_builder(self.wf.name, payload)

	def test_save_refuses_a_stale_copy(self):
		payload = payload_of(wb.get_builder_data(self.wf.name))
		payload["modified"] = "2000-01-01 00:00:00"
		with self.assertRaises(frappe.ValidationError):
			wb.save_builder(self.wf.name, payload)

	def test_save_does_not_take_another_workflows_row(self):
		other = make_workflow(self.doctype)
		foreign = other.transitions[0].name
		payload = payload_of(wb.get_builder_data(self.wf.name))
		payload["transitions"][0]["name"] = foreign

		wb.save_builder(self.wf.name, payload)

		self.assertEqual(frappe.db.get_value("PM Workflow Transition", foreign, "parent"), other.name)
		self.assertEqual(len(frappe.get_doc("PM Workflow", other.name).transitions), 5)
		self.assertNotIn(foreign, {t.name for t in frappe.get_doc("PM Workflow", self.wf.name).transitions})

	def test_save_stops_on_a_lint_error_and_writes_nothing(self):
		before = frappe.db.get_value("PM Workflow", self.wf.name, "modified")
		payload = payload_of(wb.get_builder_data(self.wf.name))
		payload["transitions"].append(_row("PMB Pending", "PMB Approve", "PMB Nowhere", "System Manager"))
		with self.assertRaises(frappe.ValidationError):
			wb.save_builder(self.wf.name, payload)
		self.assertEqual(frappe.db.get_value("PM Workflow", self.wf.name, "modified"), before)

	def test_save_adds_rows_and_reorders_states(self):
		payload = payload_of(wb.get_builder_data(self.wf.name))
		payload["transitions"].append(
			_row("PMB Rejected", "PMB Reject", "PMB Draft", "System Manager", condition='doc.owner == "x@y.z"')
		)
		states = payload["states"]
		states[2], states[3] = states[3], states[2]

		wb.save_builder(self.wf.name, payload)

		doc = frappe.get_doc("PM Workflow", self.wf.name)
		self.assertEqual([s.state for s in doc.states], ["PMB Draft", "PMB Pending", "PMB Rejected", "PMB Approved"])
		self.assertEqual(len(doc.transitions), 6)
		self.assertEqual(doc.transitions[-1].condition, 'doc.owner == "x@y.z"')
		self.assertEqual(doc.transitions[-1].is_generated, 0)

	def test_builder_save_skips_the_blank_state_backfill(self):
		from permission_manager.permission_manager.doctype.pm_workflow.pm_workflow import PMWorkflow

		payload = payload_of(wb.get_builder_data(self.wf.name))
		with patch.object(PMWorkflow, "update_default_workflow_status") as backfill:
			wb.save_builder(self.wf.name, payload)
		backfill.assert_not_called()

		payload = payload_of(wb.get_builder_data(self.wf.name))
		payload["stamp_blank_states"] = 1
		with patch.object(PMWorkflow, "update_default_workflow_status") as backfill:
			wb.save_builder(self.wf.name, payload)
		backfill.assert_called_once()

	def test_create_workflow_is_inactive(self):
		name = wb.create_workflow(f"_Test PMB New {frappe.generate_hash(length=5)}", self.doctype)
		doc = frappe.get_doc("PM Workflow", name)
		self.assertEqual(doc.is_active, 0)
		self.assertEqual([s.state for s in doc.states], ["Draft", "Approved"])
		self.assertEqual(len(doc.transitions), 1)
		with self.assertRaises(frappe.ValidationError):
			wb.create_workflow(name, self.doctype)

	# ── lint ──

	def codes(self, findings):
		return {f["code"] for f in findings}

	def test_lint_of_the_saved_workflow_has_no_errors(self):
		findings = wb.lint_workflow(self.wf.name)
		self.assertFalse([f for f in findings if f["severity"] == "error"], findings)
		self.assertIn("generated_rows", self.codes(findings))
		self.assertIn("self_approval", self.codes(findings))

	def test_lint_finds_broken_graphs(self):
		payload = payload_of(wb.get_builder_data(self.wf.name))
		editor = {"edit_permission_type": "Role", "allow_edit": "System Manager"}
		payload["states"].append({"state": "PMB Orphan", "doc_status": "0", **editor})
		payload["header"]["reminder_after_days"] = 0
		payload["header"]["escalate_after_days"] = 0
		rows = payload["transitions"]
		rows.append(_row("PMB Pending", "PMB Approve", "PMB Approved", "", condition="doc.docstatus =="))
		rows.append(_row("PMB Approved", "PMB Reject", "PMB Draft", "System Manager"))
		rows.append(_row("PMB Pending", "PMB Send", "PMB Approved", "System Manager", condition="doc.no_such_field > 1"))
		# Accounts Manager approves Pending -> Approved; give it the step before as well
		rows.append(_row("PMB Rejected", "PMB Approve", "PMB Pending", "Accounts Manager"))

		findings = wb.lint_workflow(self.wf.name, payload)
		codes = self.codes(findings)
		for expected in (
			"condition_syntax",
			"submitted_to_draft",
			"no_approver",
			"unreachable",
			"condition_unknown_field",
			"same_role_twice",
			"no_sla",
		):
			self.assertIn(expected, codes, expected)

	def test_lint_flags_a_rejected_state_its_senders_cannot_leave(self):
		payload = payload_of(wb.get_builder_data(self.wf.name))
		for t in payload["transitions"]:
			if t["state"] == "PMB Rejected":
				t["allowed"] = "Accounts Manager"
		codes = self.codes(wb.lint_workflow(self.wf.name, payload))
		self.assertIn("stranded_after_reject", codes)

	def test_lint_flags_a_dead_end(self):
		payload = payload_of(wb.get_builder_data(self.wf.name))
		payload["transitions"] = [t for t in payload["transitions"] if t["state"] != "PMB Rejected"]
		self.assertIn("dead_end", self.codes(wb.lint_workflow(self.wf.name, payload)))

	# ── simulate ──

	def test_simulate_sample_document_walks_to_the_submitted_state(self):
		result = wb.simulate(self.wf.name, values={"owner": "Administrator"}, as_user="Administrator")
		self.assertEqual(result["start"], "PMB Draft")
		self.assertEqual([s["state"] for s in result["path"]], ["PMB Draft", "PMB Pending", "PMB Approved"])
		approve = next(r for r in result["routes"] if r["action"] == "PMB Approve")
		# the hand-written row needs docstatus 1, the generated row has no condition
		self.assertEqual([row["result"] for row in approve["rows"]], [False, True])
		self.assertTrue(approve["live"])
		self.assertTrue(approve["can_act"])
		self.assertEqual(approve["rows"][1]["approver"]["kind"], "role")
		reject = next(r for r in result["routes"] if r["action"] == "PMB Reject")
		self.assertTrue(reject["back"])

	def test_simulate_reports_errors_and_session_conditions(self):
		payload = payload_of(wb.get_builder_data(self.wf.name))
		for t in payload["transitions"]:
			if t["action"] == "PMB Send" and t["state"] == "PMB Draft":
				t["condition"] = "doc.missing_attr.upper() == 'X'"
			if t["action"] == "PMB Reject":
				t["condition"] = 'frappe.session.user == "someone"'
		result = wb.simulate(self.wf.name, values={}, payload=payload)
		send = next(r for r in result["routes"] if r["from"] == "PMB Draft")
		self.assertEqual(send["rows"][0]["result"], "error")
		self.assertFalse(send["live"])
		reject = next(r for r in result["routes"] if r["action"] == "PMB Reject")
		self.assertEqual(reject["rows"][0]["result"], "session")
		self.assertEqual([s["state"] for s in result["path"]], ["PMB Draft"])

	def test_simulate_can_start_part_way(self):
		result = wb.simulate(self.wf.name, values={}, start_state="PMB Pending", as_user="Administrator")
		self.assertEqual([s["state"] for s in result["path"]], ["PMB Pending", "PMB Approved"])
		self.assertEqual(result["path"][1]["via"]["action"], "PMB Approve")


class TestWorkflowAutomation(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.doctype = _routed_doctype()
		if cls.doctype:
			_ensure_masters()

	def setUp(self):
		if not self.doctype:
			self.skipTest("no doctype with a workflow_state field on this site")
		frappe.set_user("Administrator")

	def test_resolve_recipients_reads_users_roles_and_addresses(self):
		emails = auto.resolve_recipients("Administrator, someone@example.com\nnot a thing; someone@example.com")
		self.assertEqual(emails, ["someone@example.com"])

		role_users = frappe.get_all(
			"Has Role", filters={"role": "System Manager", "parenttype": "User"}, pluck="parent"
		)
		expected = set(
			frappe.get_all(
				"User",
				filters={"name": ["in", [u for u in role_users if u not in ("Administrator", "Guest")] or ["-"]], "enabled": 1},
				pluck="email",
			)
		)
		self.assertEqual(set(auto.resolve_recipients("System Manager", limit=10_000)), {e for e in expected if e})

	def test_state_settings_override_the_workflow(self):
		wf = make_workflow(self.doctype)
		wf.states[1].sla_reminder_days = 2
		wf.states[1].sla_escalate_to = "state-escalation@example.com"
		wf.flags.skip_default_state_stamp = True
		wf.save(ignore_permissions=True)
		row = frappe._dict(
			name=wf.name,
			reminder_after_days=5,
			escalate_after_days=9,
			escalation_email="wf-escalation@example.com",
		)
		pending = auto.sla_for(row, "PMB Pending")
		self.assertEqual((pending["remind_days"], pending["escalate_days"]), (2, 9))
		self.assertEqual(pending["escalate_to"], ["state-escalation@example.com"])
		draft = auto.sla_for(row, "PMB Draft")
		self.assertEqual((draft["remind_days"], draft["escalate_days"]), (5, 9))
		self.assertEqual(draft["escalate_to"], ["wf-escalation@example.com"])
		frappe.clear_document_cache("PM Workflow", wf.name)

	def test_entered_state_needs_a_change_or_an_insert(self):
		doc = frappe.new_doc(self.doctype)
		self.assertFalse(auto.entered_state(doc, "workflow_state", "PMB Pending"))
		doc.flags.in_insert = True
		self.assertTrue(auto.entered_state(doc, "workflow_state", "PMB Pending"))
		doc.flags.in_insert = False
		doc._doc_before_save = frappe._dict(workflow_state="PMB Draft")
		self.assertTrue(auto.entered_state(doc, "workflow_state", "PMB Pending"))
		doc._doc_before_save = frappe._dict(workflow_state="PMB Pending")
		self.assertFalse(auto.entered_state(doc, "workflow_state", "PMB Pending"))

	def test_notify_on_enter_emails_the_named_people_and_the_creator(self):
		wf = make_workflow(self.doctype)
		wf.states[1].notify_on_enter = 1
		wf.states[1].notify_recipients = "notify-me@example.com"
		wf.states[1].notify_creator = 1
		wf.flags.skip_default_state_stamp = True
		wf.save(ignore_permissions=True)
		frappe.clear_document_cache("PM Workflow", wf.name)

		doc = frappe.new_doc(self.doctype)
		doc.name = "PMB-TEST-1"
		doc.owner = "Administrator"
		doc._doc_before_save = frappe._dict(workflow_state="PMB Draft")
		with patch.object(frappe, "sendmail") as sendmail:
			auto.notify_on_state_enter(doc, wf.name, "PMB Pending")
			auto.notify_on_state_enter(doc, wf.name, "PMB Draft")  # not enabled on Draft
		sendmail.assert_called_once()
		self.assertEqual(sendmail.call_args.kwargs["recipients"], ["notify-me@example.com"])
		self.assertIn("PMB Pending", sendmail.call_args.kwargs["subject"])
		frappe.clear_document_cache("PM Workflow", wf.name)
