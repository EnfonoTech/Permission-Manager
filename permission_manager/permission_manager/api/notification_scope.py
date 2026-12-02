# permission_manager/permission_manager/api/notification_scope.py
"""Who may be told about a document: only people who could open it.

A role is site-wide and a document is not. Broadcasting an approval to "everyone holding the
role" told the Bahrain approvers about Oman customers and the Oman counter-sale users about
Bahrain vouchers, and each notification linked to a document the person's User Permissions
(Company, Branch, ...) or the doctype's own rules keep them off. The inbox already holds
role-routed rows to documents the user may open (`approvals._documents_user_can_open`); this is the
same rule for the notifications that announce them.

Small and import-light on purpose, so the rule can be tested without a site.
"""

import frappe
from frappe.model.document import Document

#: The most people one role's broadcast reaches (it was 50 before the permission filter, taken from
#: whoever the database listed first; now it is the first 50 who may actually open the document).
ROLE_NOTIFY_CAP = 50


def users_who_may_open(doc, users) -> set:
    """The users, out of those given, who may open `doc`.

    The document is loaded once and every user is asked what the form asks: read permission on
    this document, with User Permissions and the doctype's has_permission hooks applied. A user the
    question cannot be answered for is left out -- they still find the approval in their inbox if
    it is theirs, and a notification must never carry a document to someone not entitled to it.
    """
    users = [u for u in dict.fromkeys(users or []) if u]
    if not users:
        return set()

    doctype, docname = doc.get("doctype"), doc.get("name")
    ref = doc
    if not isinstance(ref, Document):
        try:
            ref = frappe.get_doc(doctype, docname)
        except Exception:
            return set()

    allowed = set()
    for user in users:
        try:
            if frappe.has_permission(doctype, "read", doc=ref, user=user, raise_exception=False):
                allowed.add(user)
        except Exception:
            continue
    return allowed


def role_recipients(role, doc, exclude=()) -> set:
    """Enabled holders of `role` who may open `doc`, at most `ROLE_NOTIFY_CAP` of them (the
    first by name, so the same people are chosen every time)."""
    holders = set(
        frappe.get_all("Has Role", filters={"role": role, "parenttype": "User"}, pluck="parent")
    ) - set(exclude)
    if not holders:
        return set()

    enabled = frappe.get_all(
        "User", filters={"name": ["in", sorted(holders)], "enabled": 1}, pluck="name"
    )
    return set(sorted(users_who_may_open(doc, enabled))[:ROLE_NOTIFY_CAP])
