# permission_manager/permission_manager/api/approver_away.py
"""Out of office for approvers: self-service, and covering role queues too.

`PM Approver Delegation` used to reach only the approvers chosen through the employee approval
chain (workflow._apply_delegation). Role queues -- PO Approver, HO Accounts, General Manager --
ignored it, so an approver on leave left their share of a queue to whoever else held the role,
and a queue held by one person stopped dead. Only a System Manager or HR Manager could create a
delegation, and nobody could see one from the approvals page.

Here an approver records their own absence ("away from / to / substitute") and, while it runs,
the substitute may act on the role-routed approvals the absent approver could have acted on:

* only roles that mean a desk (everyone holds All; System Manager is not delegated through this);
* only documents the ABSENT approver could open themselves -- the substitute stands in for them,
  never for more than them -- and the substitute must be able to open the document as well;
* the transition's condition and the self-approval rule apply to the substitute as to anyone.

Whoever may act is also told: the bell, the action email and the closed-row event reach the
substitute (role_cover), and reminders go to them instead of the person who is away.

Authority is checked in the engine (workflow.get_allowed_transitions_for_user); the inbox only
mirrors it so the right rows and buttons appear.
"""

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, cint, date_diff, getdate, nowdate

from permission_manager.permission_manager.api.notification_scope import users_who_may_open

#: Roles that do not make two people the same approval desk, and so are never delegated here.
NOT_DELEGATED = {"All", "Guest", "Desk User", "Administrator", "System Manager"}

#: The longest absence one record may cover. Longer cover is a role change, not a delegation.
MAX_AWAY_DAYS = 90

_LOCAL_KEY = "pm_delegated_roles_cache"


def _active_delegations_to(user: str) -> list:
    if not user or user in ("Administrator", "Guest"):
        return []
    if not frappe.db.table_exists("PM Approver Delegation"):
        return []
    today = nowdate()
    return frappe.get_all(
        "PM Approver Delegation",
        filters={
            "substitute_approver": user,
            "is_active": 1,
            "from_date": ["<=", today],
            "to_date": [">=", today],
        },
        fields=["name", "original_approver", "scope", "module", "document_type_name"],
        order_by="creation desc",
    )


def _covers(delegation, doctype: str | None) -> bool:
    scope = delegation.scope or "All DocTypes"
    if scope == "All DocTypes":
        return True
    if not doctype:
        return False
    if scope == "Specific DocType":
        return delegation.document_type_name == doctype
    if scope == "Specific Module":
        module = frappe.get_cached_value("DocType", doctype, "module")
        return bool(module) and delegation.module == module
    return False


def delegated_roles(user: str, doctype: str | None = None) -> dict:
    """role -> [original approvers] the `user` is currently covering for, for this doctype.

    Cached for the request: the engine asks once per transition lookup.
    """
    cache = _local_cache()
    key = (user, doctype)
    if key in cache:
        return cache[key]

    out: dict = {}
    for d in _active_delegations_to(user):
        if not _covers(d, doctype):
            continue
        if not frappe.db.get_value("User", {"name": d.original_approver, "enabled": 1}, "name"):
            continue
        for role in frappe.get_roles(d.original_approver):
            if role in NOT_DELEGATED:
                continue
            out.setdefault(role, [])
            if d.original_approver not in out[role]:
                out[role].append(d.original_approver)
    cache[key] = out
    return out


def _local_cache() -> dict:
    """A dict that lives as long as the request (frappe.local is reset for each one)."""
    cache = getattr(frappe.local, _LOCAL_KEY, None)
    if cache is None:
        cache = {}
        setattr(frappe.local, _LOCAL_KEY, cache)
    return cache


def clear_cache():
    setattr(frappe.local, _LOCAL_KEY, {})


def raisers_of(doc) -> set:
    """Who raised the document: its owner and the submitter its workflow actions recorded."""
    from permission_manager.permission_manager.workflow import get_original_submitter

    people = {doc.get("owner")}
    try:
        people.add(get_original_submitter(doc))
    except Exception:
        pass
    return {p for p in people if p}


def covering_for_doc(user: str, role: str, doc) -> str | None:
    """The absent approver `user` may stand in for on this document through `role`, if any.

    The absent approver must be able to open the document: a substitute never reaches further
    than the person they cover for.
    """
    if doc is None:
        return None
    return next(_covered_by(user, role, doc), None)


def _covered_by(user: str, role: str, doc):
    """Every absent approver `user` stands in for on this document through `role`."""
    doctype = doc.get("doctype")
    raised_by = raisers_of(doc)
    for original in delegated_roles(user, doctype).get(role, []):
        # Never on a document the absent approver raised: a stand-in chosen by its author would
        # approve it past the self-approval rule the author is held to.
        if original in raised_by:
            continue
        try:
            if frappe.has_permission(doctype, "read", doc=doc, user=original):
                yield original
        except Exception:
            continue


# ─── Telling the substitute ───────────────────────────────────────────────────

def _running_delegations(doctype: str) -> list:
    """Today's delegations that cover this doctype."""
    if not frappe.db.table_exists("PM Approver Delegation"):
        return []
    today = nowdate()
    rows = frappe.get_all(
        "PM Approver Delegation",
        filters={"is_active": 1, "from_date": ["<=", today], "to_date": [">=", today]},
        fields=["substitute_approver", "scope", "module", "document_type_name"],
    )
    return [d for d in rows if _covers(d, doctype)]


def role_cover(role: str, doc) -> dict:
    """absent approver -> [substitutes standing in for them on `doc` through `role`].

    The mirror of covering_for_doc, for telling people rather than letting them act, and held to
    the same rules, so only somebody who could act is told. `doc` is a Document, or anything with
    doctype and name; it is loaded only when somebody is actually away.

    Never raises: this is asked while a document is being saved.
    """
    try:
        if not role or role in NOT_DELEGATED:
            return {}
        doctype = doc.get("doctype")
        substitutes = sorted(
            {d.substitute_approver for d in _running_delegations(doctype) if d.substitute_approver}
        )
        if not substitutes:
            return {}
        if not isinstance(doc, Document):
            doc = frappe.get_doc(doctype, doc.get("name"))
        enabled = frappe.get_all(
            "User", filters={"name": ["in", substitutes], "enabled": 1}, pluck="name"
        )
        out: dict = {}
        for substitute in sorted(users_who_may_open(doc, enabled)):
            for original in _covered_by(substitute, role, doc):
                out.setdefault(original, []).append(substitute)
        return out
    except Exception:
        frappe.log_error(title="PM: could not work out who covers an absent approver")
        return {}


def substitutes_for(role: str, doc) -> set:
    """Everyone standing in for a holder of `role` on `doc`."""
    return {s for substitutes in role_cover(role, doc).values() for s in substitutes}


def hand_to_substitutes(holders, role: str, doc, exclude=()) -> list:
    """`holders` of `role` as a reminder should reach them: an absent one replaced by whoever
    stands in. One whose only substitute is in `exclude` (the person sending it) stays."""
    cover = {
        original: [s for s in substitutes if s not in exclude]
        for original, substitutes in role_cover(role, doc).items()
    }
    away = {original for original, substitutes in cover.items() if substitutes}
    out = [u for u in holders if u not in away]
    for substitutes in cover.values():
        out += [s for s in substitutes if s not in out]
    return out


# ─── Self-service endpoints ───────────────────────────────────────────────────

def _row(d) -> dict:
    return {
        "name": d.name,
        "original_approver": d.original_approver,
        "original_name": frappe.utils.get_fullname(d.original_approver),
        "substitute_approver": d.substitute_approver,
        "substitute_name": frappe.utils.get_fullname(d.substitute_approver),
        "from_date": str(d.from_date),
        "to_date": str(d.to_date),
        "reason": d.reason or "",
        "scope": d.scope or "All DocTypes",
        "running": getdate(d.from_date) <= getdate(nowdate()) <= getdate(d.to_date),
    }


@frappe.whitelist()
def get_my_away() -> dict:
    """My current or upcoming absence, and whom I am covering for today."""
    user = frappe.session.user
    if not frappe.db.table_exists("PM Approver Delegation"):
        return {"mine": [], "covering": []}
    fields = ["name", "original_approver", "substitute_approver", "from_date", "to_date",
              "reason", "scope"]
    mine = frappe.get_all(
        "PM Approver Delegation",
        filters={"original_approver": user, "is_active": 1, "to_date": [">=", nowdate()]},
        fields=fields, order_by="from_date asc",
    )
    covering = frappe.get_all(
        "PM Approver Delegation",
        filters={"substitute_approver": user, "is_active": 1,
                 "from_date": ["<=", nowdate()], "to_date": [">=", nowdate()]},
        fields=fields, order_by="from_date asc",
    )
    return {"mine": [_row(d) for d in mine], "covering": [_row(d) for d in covering]}


@frappe.whitelist(methods=["POST"])
def set_my_away(substitute: str, from_date: str, to_date: str, reason: str = "") -> dict:
    """Record my own absence and who covers my approvals while it runs."""
    user = frappe.session.user
    if user in ("Administrator", "Guest"):
        frappe.throw(_("Record an absence as the approver who will be away."))

    if not substitute or substitute == user:
        frappe.throw(_("Choose somebody other than yourself to cover your approvals."))
    sub = frappe.db.get_value("User", substitute, ["enabled", "user_type"], as_dict=True)
    if not sub or not cint(sub.enabled) or sub.user_type != "System User":
        frappe.throw(_("{0} is not an active desk user.").format(substitute))

    try:
        start, end = getdate(from_date), getdate(to_date)
    except Exception:
        frappe.throw(_("Enter valid From and To dates."))
    if not start or not end:
        frappe.throw(_("Enter valid From and To dates."))
    if start > end:
        frappe.throw(_("From Date cannot be after To Date."))
    if end < getdate(nowdate()):
        frappe.throw(_("That absence has already ended."))
    if date_diff(end, start) + 1 > MAX_AWAY_DAYS:
        frappe.throw(_("One absence may cover at most {0} days.").format(MAX_AWAY_DAYS))

    # one absence at a time: overlapping records would leave two substitutes racing for one queue
    overlapping = frappe.get_all(
        "PM Approver Delegation",
        filters={"original_approver": user, "is_active": 1,
                 "from_date": ["<=", str(end)], "to_date": [">=", str(start)]},
        pluck="name",
    )
    if overlapping:
        frappe.throw(_("You already have an absence recorded for those dates. End it first."))

    doc = frappe.get_doc({
        "doctype": "PM Approver Delegation",
        "original_approver": user,
        "substitute_approver": substitute,
        "from_date": str(start),
        "to_date": str(end),
        "is_active": 1,
        "scope": "All DocTypes",
        "reason": (reason or "").strip()[:500],
        "delegated_by": user,
    })
    # The doctype is created by System / HR Managers; recording one's OWN absence is the one case
    # anybody may do, and every field that matters was validated above.
    doc.insert(ignore_permissions=True)

    try:
        frappe.get_doc({
            "doctype": "Notification Log",
            "subject": _("{0} asked you to cover their approvals, {1} to {2}").format(
                frappe.utils.get_fullname(user),
                frappe.utils.formatdate(start), frappe.utils.formatdate(end),
            ),
            "for_user": substitute,
            "type": "Alert",
            "from_user": user,
            "document_type": "PM Approver Delegation",
            "document_name": doc.name,
        }).insert(ignore_permissions=True)
    except Exception:
        frappe.log_error(title="PM: could not notify the substitute approver")

    clear_cache()
    return _row(doc)


@frappe.whitelist(methods=["POST"])
def end_my_away(name: str) -> dict:
    """End (or call off) an absence I recorded."""
    user = frappe.session.user
    row = frappe.db.get_value("PM Approver Delegation", name,
                              ["original_approver", "from_date"], as_dict=True)
    if not row:
        frappe.throw(_("Absence {0} not found.").format(name))
    if row.original_approver != user and "System Manager" not in frappe.get_roles(user):
        frappe.throw(_("You can only end your own absence."), frappe.PermissionError)

    # Switched off rather than deleted: who covered for whom, and when, stays on record. An
    # absence already under way is closed at yesterday; one not yet started keeps its dates.
    values = {"is_active": 0}
    if getdate(row.from_date) <= getdate(nowdate()):
        values["to_date"] = max(getdate(row.from_date), getdate(add_days(nowdate(), -1)))
    frappe.db.set_value("PM Approver Delegation", name, values)
    clear_cache()
    return {"ended": name}
