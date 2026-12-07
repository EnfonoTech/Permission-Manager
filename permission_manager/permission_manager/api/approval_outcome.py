# permission_manager/permission_manager/api/approval_outcome.py
"""Telling people what happened to a document.

1. The initiator. Only a return for correction told the person who raised a document anything
   (and only in the bell: a Notification Log of type Alert never sends email). A plain Reject,
   the final approval and a cancellation said nothing, so people found out by opening the
   document. Now: always on Reject / final approval / cancellation, and on every step when
   PM Settings asks for it -- bell and email, as the approver side gets.

2. The other holders of a role queue. When one holder acts, the row stayed on everybody else's
   page until they pressed Refresh, and they found out by pressing a button that then failed.
   A small realtime event now tells the page to drop the row as soon as somebody handles it.
"""

import frappe
from frappe import _
from frappe.utils import cint, escape_html, get_url

from permission_manager.permission_manager.api.inbox_rules import is_reject_action

_NOT_A_PERSON = ("Administrator", "Guest")


def _each_step_enabled() -> bool:
    try:
        return bool(cint(frappe.get_cached_doc("PM Settings").get("notify_initiator_each_step")))
    except Exception:
        return False


def outcome_kind(action: str, next_state, old_docstatus: int, new_docstatus: int,
                 sent_back: set) -> str | None:
    """rejected / approved / cancelled / moved, or None when nobody needs telling."""
    target = next_state.state if next_state else ""
    if is_reject_action(action) or target in (sent_back or set()):
        return "rejected"
    if new_docstatus == 2:
        return "cancelled"
    if new_docstatus == 1 and old_docstatus == 0:
        return "approved"
    return "moved"


def notify_initiator(doc, action: str, comment: str, from_state: str, next_state,
                     old_docstatus: int, actor: str, submitter: str):
    """Tell the person who raised `doc` what an approver just did with it. Never raises."""
    try:
        if not submitter or submitter == actor or submitter in _NOT_A_PERSON:
            return
        if not frappe.db.get_value("User", {"name": submitter, "enabled": 1}, "name"):
            return

        from permission_manager.permission_manager.api.approvals import sent_back_states

        kind = outcome_kind(action, next_state, old_docstatus, cint(doc.docstatus),
                            sent_back_states().get(doc.doctype, set()))
        if kind == "moved" and not _each_step_enabled():
            return

        who = frappe.utils.get_fullname(actor)
        label = "%s %s" % (_(doc.doctype), doc.name)
        to_state = next_state.state if next_state else ""
        subject = {
            "rejected":  _("{0} was rejected by {1}").format(label, who),
            "approved":  _("{0} was approved by {1}").format(label, who),
            "cancelled": _("{0} was cancelled by {1}").format(label, who),
            "moved":     _("{0} moved to {1} by {2}").format(label, to_state, who),
        }[kind]

        link = get_url("/app/%s/%s" % (doc.doctype.lower().replace(" ", "-"), doc.name))
        body = "<p>" + escape_html(_("{0} applied {1} on {2}: {3} → {4}.").format(
            who, _(action), label, from_state or _("Draft"), to_state)) + "</p>"
        if comment:
            body += "<p><strong>" + escape_html(_("Reason:") if kind == "rejected" else _("Note:")) \
                + "</strong> " + escape_html(comment) + "</p>"
        elif kind == "rejected":
            body += "<p>" + escape_html(_("No reason was given.")) + "</p>"
        body += '<p><a href="' + escape_html(link) + '">' + escape_html(_("Open {0}").format(doc.name)) + "</a></p>"

        frappe.get_doc({
            "doctype": "Notification Log",
            "subject": subject,
            "for_user": submitter,
            "type": "Alert",
            "document_type": doc.doctype,
            "document_name": doc.name,
            "from_user": actor,
            "email_content": body,
        }).insert(ignore_permissions=True)

        # The state's own "Notify When Entered" may already email the creator; one email is enough.
        if next_state and cint(next_state.get("notify_on_enter")) and cint(next_state.get("notify_creator")) \
                and submitter == doc.owner:
            return
        email = frappe.db.get_value("User", submitter, "email")
        if email:
            frappe.sendmail(recipients=[email], subject=subject, message=body,
                            reference_doctype=doc.doctype, reference_name=doc.name)
    except Exception:
        frappe.log_error(title="PM Workflow: could not notify the initiator",
                         reference_doctype=doc.get("doctype"), reference_name=doc.get("name"))


def notify_returned_by_email(doc, submitter: str, returned_by: str, reason: str):
    """The return-for-correction notice only reached the bell; send the email it promised."""
    try:
        email = frappe.db.get_value("User", {"name": submitter, "enabled": 1}, "email")
        if not email:
            return
        who = frappe.utils.get_fullname(returned_by)
        subject = _("{0} {1} was returned for correction").format(_(doc.doctype), doc.name)
        link = get_url("/app/%s/%s" % (doc.doctype.lower().replace(" ", "-"), doc.name))
        body = (
            "<p>" + escape_html(_("{0} returned {1} {2} for correction.").format(who, _(doc.doctype), doc.name))
            + "</p><p><strong>" + escape_html(_("Reason:")) + "</strong> "
            + escape_html(reason or _("No reason provided")) + "</p>"
            + '<p><a href="' + escape_html(link) + '">' + escape_html(_("Open {0}").format(doc.name)) + "</a></p>"
        )
        frappe.sendmail(recipients=[email], subject=subject, message=body,
                        reference_doctype=doc.doctype, reference_name=doc.name)
    except Exception:
        frappe.log_error(title="PM Workflow: could not email the return for correction")


# ─── Live update for the other holders of a queue ─────────────────────────────

def queue_actions_closed(doctype: str, docname: str, closed: list, actor: str):
    """Called after an engine move closed these action rows: tell their other holders' pages."""
    if not closed:
        return
    try:
        frappe.enqueue(
            "permission_manager.permission_manager.api.approval_outcome.publish_actions_closed",
            queue="short",
            enqueue_after_commit=True,
            now=bool(frappe.flags.in_test),
            doctype=doctype,
            docname=docname,
            action_names=[c.name for c in closed],
            assigned=[c.assigned_to for c in closed if c.assigned_to],
            actor=actor,
            states=sorted({c.workflow_state for c in closed if c.get("workflow_state")}),
        )
    except Exception:
        frappe.log_error(title="PM Workflow: could not queue the approval-closed event")


def publish_actions_closed(doctype, docname, action_names, assigned, actor, states=None):
    """Background: the realtime event, only to people who may open the document."""
    from permission_manager.permission_manager.api.approver_away import substitutes_for
    from permission_manager.permission_manager.api.notification_scope import (
        role_recipients,
        users_who_may_open,
    )

    try:
        doc = frappe.get_doc(doctype, docname)
    except Exception:
        return
    users = set(assigned or [])
    for p in frappe.get_all("PM Workflow Action Permitted Role",
                            filters={"parent": ["in", action_names or []]},
                            fields=["approver_type", "approver"]):
        if p.approver_type == "Role":
            users |= role_recipients(p.approver, doc, exclude=_NOT_A_PERSON + (actor,))
            users |= substitutes_for(p.approver, doc)
        elif p.approver:
            users.add(p.approver)
    users = users_who_may_open(doc, [u for u in users if u and u not in _NOT_A_PERSON and u != actor])
    # the stages that closed: a page drops only rows at those, never one the document has just
    # arrived at (a holder of both levels keeps the next one)
    message = {"doctype": doctype, "docname": docname, "by": frappe.utils.get_fullname(actor),
               "states": states or []}
    for user in users:
        frappe.publish_realtime("pm_approval_action_closed", message, user=user)
