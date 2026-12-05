# Copyright (c) 2026, siva <siva@enfono.com>
# License: MIT
"""Per-state automation of a PM Workflow (the Automation section of PM Workflow Document State).

- notify_on_enter / notify_recipients / notify_creator: an email when a document moves into
  the state, sent from process_workflow_actions (on_update of every routed document).
- sla_reminder_days / sla_escalate_days / sla_escalate_to: per-state overrides of the
  workflow's Reminder After Days / Escalate After Days / Escalation Email, read by the daily
  send_approval_reminders.

Recipients are written as users, roles or email addresses, comma separated or one per line.
"""

import re

import frappe
from frappe import _
from frappe.utils import cint, cstr, escape_html, get_url_to_form, validate_email_address

RECIPIENT_SPLIT = re.compile(r"[,;\n]+")
NOT_A_PERSON = ("Administrator", "Guest")


def resolve_recipients(spec: str | None, limit: int = 50) -> list[str]:
	"""Email addresses for a recipients field: each entry a user, a role or an address.

	Disabled users, Administrator and Guest are skipped; order is kept and duplicates dropped.
	"""
	emails = []
	for token in RECIPIENT_SPLIT.split(cstr(spec)):
		token = token.strip()
		if not token:
			continue
		if frappe.db.exists("User", token):
			if token not in NOT_A_PERSON:
				email = frappe.db.get_value("User", {"name": token, "enabled": 1}, "email")
				if email:
					emails.append(email)
		elif frappe.db.exists("Role", token):
			users = frappe.get_all(
				"Has Role", filters={"role": token, "parenttype": "User"}, pluck="parent", distinct=True
			)
			users = [u for u in users if u not in NOT_A_PERSON]
			if users:
				emails += frappe.get_all(
					"User", filters={"name": ["in", users], "enabled": 1}, pluck="email", order_by="name asc"
				)
		elif validate_email_address(token):
			emails.append(token)

	out = []
	for email in emails:
		if email and email not in out:
			out.append(email)
	return out[:limit]


def state_row(workflow_name: str, state: str):
	"""The PM Workflow Document State row for `state`, from the cached workflow."""
	if not workflow_name or not state:
		return None
	wf = frappe.get_cached_doc("PM Workflow", workflow_name)
	return next((s for s in wf.states if s.state == state), None)


def entered_state(doc, state_field: str, current_state: str) -> bool:
	"""Did this save move the document into `current_state`?

	A first insert enters its state. Any other save enters it only when the stored state
	before the save was different; when there is no before-image to compare with, the answer
	is no, so an unrelated save never sends a notification.
	"""
	if not current_state:
		return False
	previous = doc.get_doc_before_save()
	if previous is None:
		return bool(doc.flags.get("in_insert"))
	return cstr(previous.get(state_field)) != cstr(current_state)


def notify_on_state_enter(doc, workflow_name: str, current_state: str):
	row = state_row(workflow_name, current_state)
	if not row or not cint(row.get("notify_on_enter")):
		return
	wf = frappe.get_cached_doc("PM Workflow", workflow_name)
	if not entered_state(doc, wf.workflow_state_field or "workflow_state", current_state):
		return

	recipients = resolve_recipients(row.get("notify_recipients"))
	if cint(row.get("notify_creator")) and doc.get("owner") and doc.get("owner") not in NOT_A_PERSON:
		owner_email = frappe.db.get_value("User", {"name": doc.get("owner"), "enabled": 1}, "email")
		if owner_email and owner_email not in recipients:
			recipients.append(owner_email)

	# the person who just moved it does not need telling
	actor_email = frappe.db.get_value("User", frappe.session.user, "email")
	recipients = [r for r in recipients if r != actor_email]
	if not recipients:
		return

	doctype_label = _(doc.doctype)
	link = get_url_to_form(doc.doctype, doc.name)
	actor = frappe.utils.get_fullname(frappe.session.user)
	note = f"<p>{escape_html(cstr(row.get('message')))}</p>" if row.get("message") else ""
	message = (
		"<p>"
		+ _("{0} moved {1} {2} to {3}.").format(
			escape_html(actor),
			escape_html(doctype_label),
			f'<a href="{link}">{escape_html(cstr(doc.name))}</a>',
			f"<strong>{escape_html(cstr(current_state))}</strong>",
		)
		+ "</p>"
		+ note
	)
	frappe.sendmail(
		recipients=recipients,
		subject=_("{0} {1} is now {2}").format(doctype_label, doc.name, current_state),
		message=message,
		reference_doctype=doc.doctype,
		reference_name=doc.name,
	)


def sla_for(workflow, state: str | None) -> dict:
	"""Reminder / escalation settings for one state: the state's own, else the workflow's.

	`workflow` is a row with name, reminder_after_days, escalate_after_days, escalation_email.
	"""
	row = state_row(workflow.name, state) if state else None
	remind = cint(row.get("sla_reminder_days")) if row else 0
	escalate = cint(row.get("sla_escalate_days")) if row else 0
	escalate_to = cstr(row.get("sla_escalate_to")).strip() if row else ""
	return {
		"remind_days": remind or cint(workflow.reminder_after_days),
		"escalate_days": escalate or cint(workflow.escalate_after_days),
		"escalate_to": resolve_recipients(escalate_to)
		if escalate_to
		else ([workflow.escalation_email] if workflow.escalation_email else []),
	}
