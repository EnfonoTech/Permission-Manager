"""
Permission Manager — Approval Inbox API
Author: siva <siva@enfono.com>

Returns all open PM Workflow Actions where the current user is the designated
approver (direct assignment OR via role). Results are grouped into:
  • Approval Pending
  • Decision Pending
  • Acknowledgement Pending

Also exposes a quick-action endpoint for applying a workflow transition
directly from the inbox without visiting the form.
"""

import frappe
from frappe import _
from frappe.utils import add_days, cint, cstr, date_diff, getdate, now_datetime, nowdate


# ─── Helpers ──────────────────────────────────────────────────────────────────

_PRIORITY_WEIGHT = {"Critical": 0, "Urgent": 0, "High": 1, "Medium": 2, "Low": 3}
_VALID_PRIORITIES = set(_PRIORITY_WEIGHT.keys())


def _categorize(state: str, action_names: list) -> str:
    """
    Categorise a pending action by reading the state name and available
    transition labels.  Keyword matching keeps this fast (no extra DB hits).
    """
    s = state.lower()
    acts = [a.lower() for a in action_names]

    ack_kw = ("acknowledge", "accept", "receive", "noted", "confirm", "read")
    if any(k in acts for k in ack_kw) or any(k in s for k in ack_kw):
        return "Acknowledgement Pending"

    approve_kw = (
        "approve", "review", "verify", "validate",
        "authoris", "authoriz", "sanction", "forward",
    )
    if any(k in acts for k in approve_kw) or any(k in s for k in approve_kw):
        return "Approval Pending"

    return "Decision Pending"


def _safe_slug(doctype: str) -> str:
    return doctype.lower().replace(" ", "-")


# ─── What the transaction is called ───────────────────────────────────────────
# A credit note is a Sales Invoice carrying `is_return`, so an approver saw the row headed
# "Sales Invoice" -- the same words as the sale it reverses, under a role literally called
# Sales Return Manager. The label is decided here rather than in the browser so the inbox, the
# History tab, the transaction filter and the analytics all say the same thing about the same
# document.
RETURN_LABELS = {
    "Sales Invoice":          "Sales Return",
    "POS Invoice":            "Sales Return",
    "Delivery Note":          "Sales Return",
    "Purchase Invoice":       "Purchase Return",
    "Purchase Receipt":       "Purchase Return",
    "Subcontracting Receipt": "Purchase Return",
}

# The filter value carries the doctype beside the flag: "Sales Return" on its own is ambiguous
# (an invoice return and a delivery return are both called that) and the history query needs a
# doctype it can hand to a filter. A bare doctype still means "all of them", so a caller that
# knows nothing of this keeps working.
_FILTER_SEP = "::"


def _returns_among(pairs) -> set:
    """Which of these (doctype, docname) documents are returns. One query per doctype."""
    wanted: dict = {}
    for doctype, docname in pairs:
        if doctype in RETURN_LABELS and docname:
            wanted.setdefault(doctype, set()).add(docname)

    found = set()
    for doctype, docnames in wanted.items():
        try:
            for row in frappe.get_all(
                doctype,
                filters={"name": ["in", list(docnames)], "is_return": 1},
                fields=["name"],
            ):
                found.add((doctype, row.name))
        except Exception:
            # a doctype whose app has since been removed, or one that never had the field:
            # it simply has no returns, and must not take the whole inbox down
            continue
    return found


def transaction_label(doctype: str, is_return: bool) -> str:
    """What to call this document in a list a human reads."""
    if is_return and doctype in RETURN_LABELS:
        return _(RETURN_LABELS[doctype])
    return _(doctype)


def transaction_filter_value(doctype: str, is_return: bool) -> str:
    """The value behind the label in the transaction dropdown.

    Marked only for the doctypes that have two readings. Everything else stays a bare doctype,
    which is what it has always been.
    """
    if doctype in RETURN_LABELS:
        return f"{doctype}{_FILTER_SEP}{1 if is_return else 0}"
    return doctype


def split_transaction_filter(value: str):
    """A filter value back into (doctype, is_return) -- is_return None meaning "either"."""
    if _blank(value):
        return None, None
    doctype, _sep, marker = cstr(value).partition(_FILTER_SEP)
    return doctype, (1 if marker == "1" else 0 if marker == "0" else None)


def _state_docstatus(doctypes) -> dict:
    """(doctype, state) -> the document status that state carries, across PM Workflows."""
    workflows = frappe.get_all("PM Workflow", filters={"document_type": ["in", list(doctypes)]},
                               fields=["name", "document_type"])
    by_name = {w.name: w.document_type for w in workflows}
    if not by_name:
        return {}
    states = {}
    for row in frappe.get_all("PM Workflow Document State",
                              filters={"parenttype": "PM Workflow", "parent": ["in", list(by_name)]},
                              fields=["parent", "state", "doc_status"]):
        states[(by_name[row.parent], row.state)] = cint(row.doc_status)
    return states


def _only_pending_docs(actions: list) -> list:
    """Keep only actions whose reference document is still in the state the action waits on.

    An action is created for the document's current state, and that state carries a document
    status: 0 for the usual approval of a draft, but 1 for a state a SUBMITTED document waits in
    -- a cancellation request, say, where the approver's answer cancels it. An action whose
    document has since moved to another status (submitted under a draft-state action, or
    cancelled) cannot be applied -- "Workflow state '...' is incompatible with document status"
    -- so it is dropped, as is one whose document no longer exists. On an unexpected query error
    we fail OPEN (keep the action) so a transient hiccup never hides a genuinely-pending
    approval."""
    if not actions:
        return actions
    by_dt: dict = {}
    for a in actions:
        if a.reference_doctype and a.reference_name:
            by_dt.setdefault(a.reference_doctype, set()).add(a.reference_name)
    docs: dict = {}
    unverified: set = set()
    for dt, names in by_dt.items():
        try:
            rows = frappe.get_all(dt, filters={"name": ["in", list(names)]},
                                  fields=["name", "docstatus", "creation"])
            for r in rows:
                docs[(dt, r.name)] = r
        except Exception:
            frappe.clear_last_message()
            unverified |= {(dt, n) for n in names}     # fail open — cannot verify, keep it

    try:
        expected_status = _state_docstatus(by_dt.keys())
    except Exception:
        frappe.clear_last_message()
        expected_status = {}

    # Carry the DOCUMENT's own creation back onto the action. The inbox dates each row by
    # when the document was raised, not by when its action row happened to be written —
    # those diverge whenever an action is created later than the document, and then a
    # three-week-old entry reads as today with nought days waiting.
    kept = []
    for a in actions:
        key = (a.reference_doctype, a.reference_name)
        if key in unverified:
            a.doc_creation = None
            kept.append(a)
            continue
        row = docs.get(key)
        if not row:
            continue
        if cint(row.docstatus) == expected_status.get((a.reference_doctype, a.workflow_state), 0):
            a.doc_creation = row.creation
            kept.append(a)
    return kept


def _documents_user_can_open(pairs) -> set:
    """The (doctype, name) pairs, out of those given, that the current user may open.

    `frappe.get_list`, never `get_all`: the list query applies the doctype's role permissions, the
    user's User Permissions (Company, Branch, Warehouse ...) and the doctype's own
    permission_query_conditions, which is how a restricted user is held to their companies. Done
    as one query per doctype, not one document load per row.

    A doctype the user has no read on at all contributes nothing: they cannot open any of it, so
    none of its rows could be acted on. Any OTHER failure keeps the rows, as `_only_pending_docs`
    does -- a hiccup must never hide a genuinely pending approval.
    """
    by_doctype: dict = {}
    for doctype, docname in pairs:
        if doctype and docname:
            by_doctype.setdefault(doctype, set()).add(docname)

    openable: set = set()
    for doctype, docnames in by_doctype.items():
        names = list(docnames)
        try:
            for start in range(0, len(names), 500):
                for name in frappe.get_list(
                    doctype,
                    filters={"name": ["in", names[start:start + 500]]},
                    pluck="name",
                    limit_page_length=0,
                ):
                    openable.add((doctype, name))
        except frappe.PermissionError:
            frappe.clear_last_message()
        except Exception:
            frappe.clear_last_message()
            openable |= {(doctype, n) for n in names}
    return openable


# ─── Main API ─────────────────────────────────────────────────────────────────

def _ladder_leave_items(user: str) -> list:
    """Leave applications waiting on `user` along the employee approval chain, as inbox rows.

    A ladder-approved leave has no PM Workflow Action (it moves on `leave_approver`), so the
    action table that feeds this page never knew about it: the approver the chain had named saw
    nothing here. Shaped like a PM row so the page draws it unchanged; `ladder` tells it to leave
    the ad-hoc forward button off, which only a PM Workflow Action can use.
    """
    from permission_manager.permission_manager.ladder_approve.leave_application.api import (
        APPROVE_ACTIONS,
        REJECT_ACTION,
        leaves_waiting_on,
    )

    rows = leaves_waiting_on(user)
    if not rows:
        return []

    now = now_datetime()
    items = []
    for r in rows:
        approve = APPROVE_ACTIONS[0] if r.final else APPROVE_ACTIONS[1]
        # Administrator sees leaves held by other people: say whose they are. Your own need no name.
        holder = ""
        if r.leave_approver and r.leave_approver != user:
            holder = (frappe.db.get_value("User", r.leave_approver, "full_name")
                      or r.leave_approver.split("@")[0])
        items.append({
            "name": "ladder::Leave Application::" + r.name,
            "doctype": "Leave Application",
            "transaction": transaction_label("Leave Application", False),
            "transaction_filter": transaction_filter_value("Leave Application", False),
            "docname": r.name,
            "date": frappe.utils.format_datetime(r.creation, "dd/MM/yy HH:mm"),
            "creation_iso": str(r.creation)[:10],
            "priority": "Medium",
            "state": _("Level {0}").format(r.level) if r.level else _("Awaiting approval"),
            "role_id": _("Approval Chain"),
            "holder": holder,
            "days": int((now - r.creation).total_seconds() / 86400),
            # who raised it, as for every other row (the employee on leave is in the preview)
            "creator": (frappe.db.get_value("User", r.owner, "full_name")
                        or (r.owner or "").split("@")[0]),
            "category": "Approval Pending",
            "available_actions": [approve, REJECT_ACTION],
            "doc_url": "/app/" + _safe_slug("Leave Application") + "/" + r.name,
            "is_adhoc": False,
            "adhoc_for": "",
            "return_to_originator": False,
            "is_waiting": False,
            "waiting_with": "",
            "ladder": True,
        })
    return items


@frappe.whitelist()
def get_my_pending_approvals() -> dict:
    """Everything waiting on the current user: PM Workflow Actions, plus leave applications
    sitting with them on the employee approval chain."""
    data = _pm_pending_approvals()
    ladder = _ladder_leave_items(frappe.session.user)
    if not ladder:
        return data

    grouped = {g["label"]: list(g["items"]) for g in data["groups"]}
    grouped.setdefault("Approval Pending", []).extend(ladder)
    for items in grouped.values():
        items.sort(key=lambda x: (_PRIORITY_WEIGHT.get(x["priority"], 3), -x["days"]))

    category_order = ["Approval Pending", "Decision Pending", "Acknowledgement Pending"]
    return {
        "groups": [{"label": cat, "items": grouped[cat]} for cat in category_order if cat in grouped],
        "total": data["total"] + len(ladder),
    }


def _pm_pending_approvals() -> dict:
    """
    Return all open PM Workflow Actions where the current user is the approver.

    Response shape:
    {
        "total": int,
        "groups": [
            {
                "label": "Approval Pending",
                "items": [ { ... }, ... ]
            },
            ...
        ]
    }
    """
    if not frappe.db.table_exists("PM Workflow Action"):
        return {"groups": [], "total": 0}

    user      = frappe.session.user
    user_roles = set(frappe.get_roles(user))

    # ── Step 1: all open actions ───────────────────────────────────────────────
    # "Forwarded" rows are included on purpose. Forwarding flips the original action to
    # Forwarded, and while it sits there it appears in no user-facing view at all — not this
    # inbox (which used to filter status == "Open"), not the list view (whose permission
    # condition hard-appends status = 'Open') and not History (which filters Completed). The
    # approver who forwarded it, and the role it belongs to, lost sight of the document until
    # somebody else finished it. They are shown here as waiting, with who is holding it, and
    # with no action buttons — see `waiting_with` below.
    # Document types whose workflow is flagged "Hide from Approvals Page". Configured on the
    # PM Workflow itself rather than listed here, so hiding or restoring one is a tick box and
    # not a deployment.
    hidden = _hidden_doctypes()

    actions = frappe.get_all(
        "PM Workflow Action",
        # Stock Entry approvals are shown ONLY in the Warehouse Dashboard,
        # not this general inbox (per ops request 2026-07-22).
        filters={"status": ["in", ["Open", "Forwarded"]],
                 "reference_doctype": ["not in", ["Stock Entry"] + hidden]},
        fields=[
            "name", "reference_doctype", "reference_name", "status",
            "workflow_state", "assigned_to", "for_submitter", "creation", "priority",
            "is_adhoc", "adhoc_for", "return_to_originator",
            # on a Forwarded row this holds the user who forwarded it
            "completed_by",
        ],
    )
    if not actions:
        return {"groups": [], "total": 0}

    # Drop actions whose reference document has left the status its waiting state carries
    # (a draft-state action on a document since submitted, or anything since cancelled): they
    # cannot be applied and only confuse approvers. A submitted document waiting in a
    # submitted-status state (a cancellation request) stays.
    actions = _only_pending_docs(actions)
    if not actions:
        return {"groups": [], "total": 0}

    # ── Step 2: load permitted_roles for all actions in one query ──────────────
    perm_rows = frappe.get_all(
        "PM Workflow Action Permitted Role",
        filters={"parent": ["in", [a.name for a in actions]]},
        fields=["parent", "approver_type", "approver"],
    )
    perms_map: dict = {}
    for p in perm_rows:
        perms_map.setdefault(p.parent, []).append(p)

    # An ad-hoc (forwarded) action deliberately carries NO permitted_roles of its own — that
    # child table is an authorisation surface, not a label, and populating it would hand every
    # holder of the role read access plus the ability to close the ad-hoc action. The role slot
    # an ad-hoc approver stands in belongs to the action it was forwarded from, so borrow the
    # label from there. One query, no N+1.
    adhoc_parents = [a.adhoc_for for a in actions if a.get("is_adhoc") and a.get("adhoc_for")]
    parent_role_map: dict = {}
    if adhoc_parents:
        for p in frappe.get_all(
            "PM Workflow Action Permitted Role",
            filters={"parent": ["in", adhoc_parents], "approver_type": "Role"},
            fields=["parent", "approver"],
        ):
            parent_role_map.setdefault(p.parent, p.approver)

    # Who is holding each Forwarded action — its open ad-hoc child. One query.
    forwarded_names = [a.name for a in actions if a.status == "Forwarded"]
    holder_of_forwarded: dict = {}
    if forwarded_names:
        for child in frappe.get_all(
            "PM Workflow Action",
            filters={"adhoc_for": ["in", forwarded_names], "status": "Open"},
            fields=["adhoc_for", "assigned_to"],
        ):
            if child.assigned_to:
                holder_of_forwarded.setdefault(child.adhoc_for, child.assigned_to)

    # ── Step 3: filter to actions I can act on ─────────────────────────────────
    my_actions = []
    is_admin = user == "Administrator"
    # actions that reached me ONLY because I hold a role they were offered to (see Step 3b)
    by_role_only: set = set()
    for act in actions:
        role_id = ""
        is_mine = False

        # a forwarded action stands in for the role of the action it came from
        adhoc_role = parent_role_map.get(act.get("adhoc_for")) if act.get("is_adhoc") else None

        # whoever forwarded an action keeps sight of it while somebody else holds it, even if
        # they do not hold the role themselves (an Administrator forwarding, for instance)
        if act.status == "Forwarded" and act.completed_by == user:
            act["role_id"] = next(
                (p.approver for p in perms_map.get(act.name, []) if p.approver_type == "Role"),
                "Direct",
            )
            my_actions.append(act)
            continue

        if is_admin:
            # Administrator is an unrestricted super-viewer: every open action is theirs.
            is_mine = True
            # NOT "Administrator": that literal used to win on every ad-hoc row, because an
            # ad-hoc action has no permitted_roles to look through, and it made a forwarded
            # action read as if the Administrator were the one holding it. Falling through to
            # "" lets the state's own role fill the gap further down.
            role_id = (
                adhoc_role
                or next(
                    (p.approver for p in perms_map.get(act.name, []) if p.approver_type == "Role"),
                    None,
                )
                or ("Ad-hoc" if act.get("is_adhoc") else "")
            )
        elif act.assigned_to == user:
            is_mine = True
            # Prefer the role name over "Direct" for display — the action may have been
            # pinned to this user via warehouse-permission resolution but still belongs to
            # a named role (e.g. "Stock Manager").  Show that role so the inbox is useful.
            role_id = (
                adhoc_role
                or next(
                    (p.approver for p in perms_map.get(act.name, []) if p.approver_type == "Role"),
                    None,
                )
                or ("Ad-hoc" if act.get("is_adhoc") else "Direct")
            )
        else:
            for p in perms_map.get(act.name, []):
                if p.approver_type == "Role" and p.approver in user_roles:
                    is_mine = True
                    role_id = p.approver
                    by_role_only.add(act.name)
                    break
                if p.approver_type == "User" and p.approver == user:
                    is_mine = True
                    role_id = next(
                        (p2.approver for p2 in perms_map.get(act.name, []) if p2.approver_type == "Role"),
                        "Direct",
                    )
                    break

        if is_mine:
            act["role_id"] = role_id
            my_actions.append(act)

    # ── Step 3b: a role is not an entitlement to every company's documents ─────
    # A role is site-wide; a document is not. The same Customer Approver / Sales Manager /
    # Accounts role is held by people of every company on the site, and the workflow behind it
    # is common to all of them, so matching on the role alone put an Oman customer in a Bahrain
    # approver's inbox (and Bahrain vouchers in an Oman counter-sale user's), with buttons that
    # could only fail: applying the action opens the document first, and that read is refused for
    # a user whose User Permissions (Company, Branch, ...) or the doctype's own permission rules
    # keep them off it. Hold the role-routed rows to documents the user may actually open.
    #
    # Only the rows that arrived through a role. One pinned to this very user (the approver
    # matrix, a reassignment, an ad-hoc forward, a forward they made) was a deliberate choice of
    # a named person, and quietly dropping it would leave a document waiting on nobody.
    if by_role_only and not is_admin:
        openable = _documents_user_can_open(
            (a.reference_doctype, a.reference_name) for a in my_actions if a.name in by_role_only
        )
        my_actions = [
            a for a in my_actions
            if a.name not in by_role_only or (a.reference_doctype, a.reference_name) in openable
        ]

    if not my_actions:
        return {"groups": [], "total": 0}

    # ── Step 4: bulk-load PM Workflow transitions for relevant doctypes ─────────
    unique_doctypes = list({a.reference_doctype for a in my_actions})

    workflows = frappe.get_all(
        "PM Workflow",
        filters={"document_type": ["in", unique_doctypes], "is_active": 1},
        fields=["name", "document_type"],
    )
    # doctype → first active workflow (simplified for inbox display)
    wf_by_doctype = {wf.document_type: wf.name for wf in workflows}
    wf_names = list(set(wf_by_doctype.values()))

    transitions_all = (
        frappe.get_all(
            "PM Workflow Transition",
            filters={"parent": ["in", wf_names]},
            fields=["parent", "state", "action", "allowed", "approver_type"],
        )
        if wf_names
        else []
    )

    # (doctype, state) → {"actions": [...], "roles": [...]}
    dt_state_map: dict = {}
    for t in transitions_all:
        dt = next((wf.document_type for wf in workflows if wf.name == t.parent), None)
        if not dt:
            continue
        key = (dt, t.state)
        entry = dt_state_map.setdefault(key, {"actions": [], "roles": []})
        if t.action and t.action not in entry["actions"]:
            entry["actions"].append(t.action)
        if t.approver_type == "Role" and t.allowed:
            entry["roles"].append(t.allowed)

    # ── Step 5: enrich every action ────────────────────────────────────────────
    today_dt = now_datetime()
    results  = []
    # which of the referenced documents are returns, one query per doctype rather than per row
    returns = _returns_among((a.reference_doctype, a.reference_name) for a in my_actions)

    for act in my_actions:
        doctype = act.reference_doctype
        docname = act.reference_name
        state   = act.workflow_state or ""

        # Priority stamped on the action record at creation time
        priority = act.priority if act.priority in _VALID_PRIORITIES else "Medium"

        # Creator full name
        creator_user = (
            act.for_submitter
            or (frappe.db.get_value(doctype, docname, "owner") if docname else "")
            or ""
        )
        creator = ""
        if creator_user:
            creator = (
                frappe.db.get_value("User", creator_user, "full_name")
                or creator_user.split("@")[0]
            )

        # Holder — who this action is currently assigned to. A Forwarded action is not held by
        # its own assignee any more: it is held by the ad-hoc approver it was forwarded to, so
        # the row says who to chase.
        is_waiting = act.status == "Forwarded"
        holder_user = holder_of_forwarded.get(act.name) if is_waiting else act.assigned_to
        holder = ""
        if holder_user:
            holder = (
                frappe.db.get_value("User", holder_user, "full_name")
                or holder_user.split("@")[0]
            )

        # Dated by the document, falling back to the action row only when the document's
        # own timestamp could not be read.
        dated_on = act.get("doc_creation") or act.creation

        # Days waiting since the document was raised
        days = int((today_dt - dated_on).total_seconds() / 86400) if dated_on else 0

        # Available transitions
        trans_info      = dt_state_map.get((doctype, state), {"actions": [], "roles": []})
        # A waiting row offers no buttons: the document is out with somebody else, and acting on
        # it from here would race the person holding it.
        avail_actions   = [] if is_waiting else trans_info["actions"]
        role_id         = act.get("role_id") or (trans_info["roles"][0] if trans_info["roles"] else "")
        # categorise on what the state can do, not on the emptied button list
        category        = _categorize(state, trans_info["actions"])

        is_return = (doctype, docname) in returns

        results.append({
            "name":              act.name,
            "doctype":           doctype,
            # what the row is headed, and the value the transaction filter matches on. The
            # doctype above stays untouched: every action, preview and link is addressed by it.
            "transaction":       transaction_label(doctype, is_return),
            "transaction_filter": transaction_filter_value(doctype, is_return),
            "docname":           docname,
            "date":              frappe.utils.format_datetime(dated_on, "dd/MM/yy HH:mm"),
            "creation_iso":      str(dated_on)[:10],
            "priority":          priority,
            "state":             state,
            "role_id":           role_id,
            "holder":            holder,
            "days":              days,
            "creator":           creator,
            "category":          category,
            "available_actions": avail_actions,
            "doc_url":           f"/app/{_safe_slug(doctype)}/{docname}",
            "is_adhoc":          bool(act.get("is_adhoc")),
            "adhoc_for":         act.get("adhoc_for") or "",
            "return_to_originator": bool(act.get("return_to_originator")),
            # forwarded and waiting on somebody else — shown, but not actionable from here
            "is_waiting":        is_waiting,
            "waiting_with":      holder,
        })

    # ── Step 6: sort within each category then group ────────────────────────────
    category_order = ["Approval Pending", "Decision Pending", "Acknowledgement Pending"]
    grouped: dict  = {}
    for r in results:
        grouped.setdefault(r["category"], []).append(r)

    for items in grouped.values():
        items.sort(key=lambda x: (_PRIORITY_WEIGHT.get(x["priority"], 3), -x["days"]))

    return {
        "groups": [
            {"label": cat, "items": grouped[cat]}
            for cat in category_order
            if cat in grouped
        ],
        "total": len(results),
    }


# ─── Quick action from inbox ──────────────────────────────────────────────────

@frappe.whitelist()
def quick_apply_workflow_action(
    doctype: str, docname: str, action: str, comment: str = "", priority: str = "Medium"
) -> dict:
    """Apply a PM Workflow transition directly from the Approval Inbox."""
    if doctype == "Leave Application":
        # a leave on the employee approval chain has no PM Workflow Action: the buttons on its
        # row are the chain's own steps (None back means this action is not one of them)
        from permission_manager.permission_manager.ladder_approve.leave_application.api import (
            apply_inbox_action,
        )

        message = apply_inbox_action(docname, action, comment)
        if message is not None:
            return {"success": True, "docname": docname, "action": action, "message": message}

    from permission_manager.permission_manager.workflow import apply_workflow

    doc = frappe.get_doc(doctype, docname)
    apply_workflow(doc.as_dict(), action, comment or None, priority or "Medium")
    return {"success": True, "docname": docname, "action": action}


# ─── Approval history (what the current user has already acted on) ────────────

_HISTORY_FIELDS = [
    "name", "reference_doctype", "reference_name",
    "workflow_state", "completed_by", "completed_by_role", "modified",
    "for_submitter",
]

# How deep the scan goes before the document cap is applied. The cap counts vouchers, but the
# rows have to be read to know which vouchers they belong to, and a document under a long
# approval chain contributes several. Generous enough to cover a busy month, bounded so a site
# with years of history still cannot ask for all of it.
_HISTORY_SCAN_ROWS = 5000


@frappe.whitelist()
def get_my_approval_history(limit: int = 200, all_users: int = 0,
                            from_date: str = None, to_date: str = None,
                            reference_doctype: str = None,
                            transaction: str = None) -> list:
    """
    Return workflow action history visible to the current user:
    - Actions the current user personally completed (approver view)
    - Actions completed on documents the current user submitted (submitter view)

    A System Manager may pass all_users=1 to see everybody's, which is the only way to answer
    "who approved this last week" without opening each document. It is bounded rather than
    open-ended: always to a date window - the caller's, or the last DEFAULT_HISTORY_DAYS - and
    to `limit` documents.

    `limit` counts DOCUMENTS, not action rows. It used to cap the rows fetched, and the tab
    then collapsed those rows to one line per document, which meant a busy doctype could crowd
    every other one out of the answer: with a few hundred Stock Entry and Journal Entry
    completions in a month, only 7 of 62 completed Payment Advice approvals survived into the
    rows the browser received, and no filtering in the browser could bring the rest back
    because they had never been sent. Counting documents makes the cap mean what the list
    shows.

    `reference_doctype` narrows the query itself, so picking a transaction type returns that
    type's history rather than whatever of it happened to fall inside a general row cap.
    """
    user = frappe.session.user
    limit = min(cint(limit) or 200, MAX_HISTORY_ROWS)

    all_users = cint(all_users) and "System Manager" in frappe.get_roles(user)
    window = _history_window(from_date, to_date)

    base = dict({"status": "Completed"}, **window)
    # `transaction` is the dropdown's own value: a doctype, optionally marked as the return
    # reading of it. It narrows the query by doctype here and the returns are sifted out below,
    # before the document cap, so asking for Sales Returns cannot be crowded out by the sales.
    picked_doctype, picked_is_return = split_transaction_filter(transaction)
    if not _blank(reference_doctype):
        base["reference_doctype"] = reference_doctype
    elif picked_doctype:
        base["reference_doctype"] = picked_doctype

    # Own view reads two scopes: what I approved, and what happened to what I submitted.
    scopes = [base] if all_users else [
        dict(base, completed_by=user),
        dict(base, for_submitter=user),
    ]

    rows, seen_names = [], set()
    for filters in scopes:
        for row in frappe.get_all(
            "PM Workflow Action",
            filters=filters,
            fields=_HISTORY_FIELDS,
            order_by="modified desc",
            limit=_HISTORY_SCAN_ROWS,
        ):
            if row.name not in seen_names:
                seen_names.add(row.name)
                rows.append(row)

    rows.sort(key=lambda r: r.modified, reverse=True)

    if picked_is_return is not None and rows:
        returns = _returns_among((r.reference_doctype, r.reference_name) for r in rows)
        rows = [
            r for r in rows
            if ((r.reference_doctype, r.reference_name) in returns) == bool(picked_is_return)
        ]

    # Keep every event of the newest `limit` documents, so the per-document event count and the
    # row expansion still see the whole chain rather than a truncated tail of it.
    keep_docs = set()
    for row in rows:
        key = (row.reference_doctype, row.reference_name)
        if key not in keep_docs and len(keep_docs) < limit:
            keep_docs.add(key)

    rows = [r for r in rows if (r.reference_doctype, r.reference_name) in keep_docs]

    return _shape_history(_dedupe_actions(rows), all_users=all_users)


# ── colleagues' approvals ─────────────────────────────────────────────────────

#: Roles everyone holds, and System Manager (who already sees everybody's history): sharing one of
#: these does not make two people colleagues on an approval desk.
_NOT_A_SHARED_DESK = {"All", "Guest", "Desk User", "Administrator", "System Manager"}


def colleague_approvals_enabled() -> bool:
    """PM Settings › Show Colleagues' Approvals. Off by default: this app is shared, and not every
    client wants approvers to see each other's decisions."""
    try:
        return bool(cint(frappe.get_cached_doc("PM Settings").get("show_colleague_approvals")))
    except Exception:
        return False


@frappe.whitelist()
def colleague_approvals_status() -> dict:
    """Whether the approvals page should offer the Colleagues tab."""
    return {"enabled": colleague_approvals_enabled()}


@frappe.whitelist()
def get_colleague_approvals(limit: int = 200, from_date: str = None, to_date: str = None,
                            reference_doctype: str = None, transaction: str = None) -> list:
    """Approvals done by OTHER people who hold one of your approver roles.

    Two approvers who share a role each see only what they approved themselves; this is the
    other half -- what the colleague on the same desk decided, so neither is blind to the
    other's work. A colleague's action counts when one of the roles it was offered to (its
    permitted roles, or the role it was completed through) is a role you hold. Rows are kept only
    for documents you can open yourself, so a branch-restricted approver does not see another
    branch's documents this way. Bounded by the same date window and document cap as History.
    """
    if not colleague_approvals_enabled():
        return []
    user = frappe.session.user
    roles = set(frappe.get_roles(user)) - _NOT_A_SHARED_DESK
    if not roles:
        return []
    limit = min(cint(limit) or 200, MAX_HISTORY_ROWS)
    window = _history_window(from_date, to_date)

    # "!=" also leaves out actions nobody completed (a NULL never compares equal or unequal)
    filters = dict({"status": "Completed", "completed_by": ["!=", user]}, **window)
    picked_doctype, picked_is_return = split_transaction_filter(transaction)
    if not _blank(reference_doctype):
        filters["reference_doctype"] = reference_doctype
    elif picked_doctype:
        filters["reference_doctype"] = picked_doctype
    hidden = set(_hidden_doctypes())

    rows = [
        r for r in frappe.get_all("PM Workflow Action", filters=filters, fields=_HISTORY_FIELDS,
                                  order_by="modified desc", limit=_HISTORY_SCAN_ROWS)
        if r.completed_by and r.reference_doctype not in hidden
    ]
    if not rows:
        return []

    offered = {}
    names = [r.name for r in rows]
    for start in range(0, len(names), 500):
        for p in frappe.get_all("PM Workflow Action Permitted Role",
                                filters={"parent": ["in", names[start:start + 500]], "approver_type": "Role"},
                                fields=["parent", "approver"]):
            offered.setdefault(p.parent, set()).add(p.approver)
    shared = {}
    for r in rows:
        mine = (offered.get(r.name, set()) | ({r.completed_by_role} if r.completed_by_role else set())) & roles
        if mine:
            shared[r.name] = mine
    rows = [r for r in rows if r.name in shared]

    if picked_is_return is not None and rows:
        returns = _returns_among((r.reference_doctype, r.reference_name) for r in rows)
        rows = [r for r in rows
                if ((r.reference_doctype, r.reference_name) in returns) == bool(picked_is_return)]

    # only documents this user may open: get_list, never get_all, so user permissions hold
    by_doctype = {}
    for r in rows:
        by_doctype.setdefault(r.reference_doctype, set()).add(r.reference_name)
    visible = set()
    for doctype, docnames in by_doctype.items():
        try:
            names = list(docnames)
            for start in range(0, len(names), 500):
                for name in frappe.get_list(doctype, filters={"name": ["in", names[start:start + 500]]},
                                            pluck="name", limit_page_length=0):
                    visible.add((doctype, name))
        except Exception:
            frappe.clear_last_message()
    rows = [r for r in rows if (r.reference_doctype, r.reference_name) in visible]

    keep_docs = set()
    for row in rows:
        key = (row.reference_doctype, row.reference_name)
        if key not in keep_docs and len(keep_docs) < limit:
            keep_docs.add(key)
    rows = [r for r in rows if (r.reference_doctype, r.reference_name) in keep_docs]

    shaped = _shape_history(_dedupe_actions(rows), all_users=True)
    for row in shaped:
        row["role"] = ", ".join(sorted(shared.get(row["name"], []))) or row["role"]
    return shaped


# ── history: bounded, and shaped without a query per row ──────────────────────

MAX_HISTORY_ROWS = 500
DEFAULT_HISTORY_DAYS = 30


def _blank(value):
    """A date the caller did not really give.

    An empty filter travels from the browser as the literal string "null" or "undefined", not
    as nothing, and getdate() rejects those - which killed the whole request rather than simply
    meaning "no date".
    """
    return value in (None, "", "null", "None", "undefined", "NaN")


def _history_window(from_date, to_date):
    """A date window is always applied. Without one this query would happily scan every
    completed action the site has ever recorded, which is the difference between a page that
    opens and a page that times out."""
    from_date = None if _blank(from_date) else from_date
    to_date = None if _blank(to_date) else to_date
    try:
        if from_date:
            getdate(from_date)
        if to_date:
            getdate(to_date)
    except Exception:
        # an unparseable date means "no date", never a failed page
        from_date = to_date = None

    if from_date and to_date:
        return {"modified": ["between", [from_date, add_days(getdate(to_date), 1)]]}
    if from_date:
        return {"modified": [">=", from_date]}
    if to_date:
        return {"modified": ["<", add_days(getdate(to_date), 1)]}
    return {"modified": [">=", add_days(nowdate(), -DEFAULT_HISTORY_DAYS)]}


def _dedupe_actions(rows):
    """One row per voucher, carrying its most recent approval event.

    A document generates an action per stage, and forwarding adds another for the same stage,
    so the tab used to list the same voucher several times - PA-26-0012-1 twice, once for its
    rejection and once for its resend. The list is meant to answer "what happened to this
    document", which is one line per document; the full sequence of who did what and when is in
    the row's expansion, so nothing is lost by collapsing here.

    Rows arrive newest first, so the first occurrence of a voucher is its latest event. The
    count of events is carried on the surviving row, so the list can say there is more inside.
    """
    counts: dict = {}
    for r in rows:
        key = (r.reference_doctype, r.reference_name)
        counts[key] = counts.get(key, 0) + 1

    seen, kept = set(), []
    for r in rows:
        key = (r.reference_doctype, r.reference_name)
        if key in seen:
            continue
        seen.add(key)
        r.event_count = counts.get(key, 1)
        kept.append(r)
    return kept


def _shape_history(rows, all_users=False):
    """Turn action records into display rows.

    Names and current document states are fetched in bulk. Doing it per row cost two queries
    each - four hundred for a normal page, a thousand once a System Manager asks for everyone's
    - and that, not the row count, is what made the tab slow.
    """
    users = {r.completed_by for r in rows if r.completed_by}
    users |= {r.get("for_submitter") for r in rows if r.get("for_submitter")}
    names = {}
    if users:
        for u in frappe.get_all("User", filters={"name": ["in", list(users)]},
                                fields=["name", "full_name"]):
            names[u.name] = u.full_name or u.name.split("@")[0]

    # current state of each referenced document, one query per doctype rather than per row
    by_doctype: dict = {}
    for r in rows:
        by_doctype.setdefault(r.reference_doctype, set()).add(r.reference_name)
    current: dict = {}
    for dt, docnames in by_doctype.items():
        try:
            if not frappe.get_meta(dt).has_field("workflow_state"):
                continue
            for d in frappe.get_all(dt, filters={"name": ["in", list(docnames)]},
                                    fields=["name", "workflow_state"]):
                current[(dt, d.name)] = d.workflow_state or ""
        except Exception:
            # a doctype that has since been removed should not take the whole tab down
            continue

    returns = _returns_among((r.reference_doctype, r.reference_name) for r in rows)

    out = []
    for r in rows:
        is_return = (r.reference_doctype, r.reference_name) in returns
        row = {
            "name": r.name,
            "doctype": r.reference_doctype,
            "transaction": transaction_label(r.reference_doctype, is_return),
            "transaction_filter": transaction_filter_value(r.reference_doctype, is_return),
            "docname": r.reference_name,
            "action_state": r.workflow_state,
            "current_state": current.get((r.reference_doctype, r.reference_name), ""),
            "role": r.completed_by_role or ("Direct" if r.completed_by else "—"),
            "completed_by": names.get(r.completed_by, "") if r.completed_by else "",
            "date": frappe.utils.format_datetime(r.modified, "dd/MM/yy HH:mm"),
            "doc_url": "/app/%s/%s" % (_safe_slug(r.reference_doctype), r.reference_name),
            "event_count": cint(r.get("event_count") or 1),
        }
        if all_users:
            row["submitted_by"] = names.get(r.get("for_submitter"), r.get("for_submitter") or "")
        out.append(row)
    return out


# ─── Approval analytics ───────────────────────────────────────────────────────

@frappe.whitelist()
def get_approval_analytics() -> dict:
    """
    Return analytics data for the approval inbox:
    - Average cycle time (days) per DocType
    - Volume by DocType (last 90 days)
    - Longest pending items
    - Approver activity (top 10 by completions in last 30 days)
    """
    if not frappe.db.table_exists("PM Workflow Action"):
        return {}

    today = now_datetime()
    days_90 = frappe.utils.add_to_date(today, days=-90)
    days_30 = frappe.utils.add_to_date(today, days=-30)

    # ── Volume and avg cycle time by DocType (completed actions, last 90 days) ─
    completed = frappe.get_all(
        "PM Workflow Action",
        filters={"status": "Completed", "creation": [">=", days_90]},
        fields=["reference_doctype", "creation", "modified"],
    )

    dt_stats: dict = {}
    for row in completed:
        dt = row.reference_doctype
        if dt not in dt_stats:
            dt_stats[dt] = {"count": 0, "total_days": 0}
        dt_stats[dt]["count"] += 1
        delta = (row.modified - row.creation).total_seconds() / 86400
        dt_stats[dt]["total_days"] += delta

    volume = [
        {
            "doctype": dt,
            "count": v["count"],
            "avg_days": round(v["total_days"] / v["count"], 1),
        }
        for dt, v in dt_stats.items()
    ]
    volume.sort(key=lambda x: -x["count"])

    # ── Longest pending (open actions, sorted by age) ─────────────────────────
    open_actions = frappe.get_all(
        "PM Workflow Action",
        filters={"status": "Open"},
        fields=["reference_doctype", "reference_name", "workflow_state", "creation", "assigned_to"],
        order_by="creation asc",
        limit=10,
    )
    longest_pending = []
    pending_returns = _returns_among((a.reference_doctype, a.reference_name) for a in open_actions)
    for a in open_actions:
        days = int((today - a.creation).total_seconds() / 86400)
        longest_pending.append({
            "doctype":  a.reference_doctype,
            "transaction": transaction_label(
                a.reference_doctype, (a.reference_doctype, a.reference_name) in pending_returns
            ),
            "docname":  a.reference_name,
            "state":    a.workflow_state,
            "days":     days,
            "doc_url":  f"/app/{_safe_slug(a.reference_doctype)}/{a.reference_name}",
        })

    # ── Top approvers (completions in last 30 days) ───────────────────────────
    recent_completed = frappe.get_all(
        "PM Workflow Action",
        filters={"status": "Completed", "modified": [">=", days_30]},
        fields=["completed_by"],
    )
    approver_counts: dict = {}
    for row in recent_completed:
        if row.completed_by:
            approver_counts[row.completed_by] = approver_counts.get(row.completed_by, 0) + 1

    top_approvers = []
    for user, count in sorted(approver_counts.items(), key=lambda x: -x[1])[:10]:
        full_name = frappe.db.get_value("User", user, "full_name") or user.split("@")[0]
        top_approvers.append({"user": user, "name": full_name, "count": count})

    # ── Summary counts ────────────────────────────────────────────────────────
    total_open = frappe.db.count("PM Workflow Action", {"status": "Open"})
    total_completed_30 = len(recent_completed)
    overdue = sum(1 for a in open_actions if (today - a.creation).days > 30)

    return {
        "summary": {
            "total_open":          total_open,
            "completed_last_30d":  total_completed_30,
            "overdue":             overdue,
        },
        "volume_by_doctype": volume[:15],
        "longest_pending":   longest_pending,
        "top_approvers":     top_approvers,
    }


# ─── Permission audit log ─────────────────────────────────────────────────────

@frappe.whitelist()
def get_permission_audit_log(
    doctype_name: str = "", role: str = "", limit: int = 200
) -> list:
    """Fetch PM Permission Log entries. System Manager only."""
    if "System Manager" not in frappe.get_roles():
        frappe.throw("Permission Studio is only accessible to System Managers.", frappe.PermissionError)

    filters: dict = {}
    if doctype_name:
        filters["doctype_name"] = doctype_name
    if role:
        filters["role"] = role

    return frappe.get_all(
        "PM Permission Log",
        filters=filters,
        fields=[
            "name", "changed_on", "changed_by", "source",
            "doctype_name", "role", "ptype", "old_value", "new_value", "note",
        ],
        order_by="changed_on desc",
        limit=int(limit),
    )


# ─── SLA reminder scheduler ───────────────────────────────────────────────────

def send_approval_reminders():
    """
    Scheduled daily job.
    For every open PM Workflow Action, check against the parent workflow's
    reminder_after_days and escalate_after_days thresholds and send emails.
    """
    if not frappe.db.table_exists("PM Workflow Action"):
        return

    today = now_datetime()

    open_actions = frappe.get_all(
        "PM Workflow Action",
        filters={"status": "Open"},
        fields=[
            "name", "reference_doctype", "reference_name",
            "workflow_state", "assigned_to", "for_submitter", "creation",
        ],
    )
    if not open_actions:
        return

    # Load permitted roles in bulk
    perm_rows = frappe.get_all(
        "PM Workflow Action Permitted Role",
        filters={"parent": ["in", [a.name for a in open_actions]]},
        fields=["parent", "approver_type", "approver"],
    )
    perm_map: dict = {}
    for p in perm_rows:
        perm_map.setdefault(p.parent, []).append(p)

    # Load workflow SLA settings per doctype
    workflows = frappe.get_all(
        "PM Workflow",
        filters={"is_active": 1},
        fields=["name", "document_type", "reminder_after_days", "escalate_after_days", "escalation_email"],
    )
    wf_by_dt: dict = {}
    for w in workflows:
        wf_by_dt.setdefault(w.document_type, []).append(w)

    from permission_manager.permission_manager.api.workflow_automation import sla_for

    for action in open_actions:
        candidates = wf_by_dt.get(action.reference_doctype)
        if not candidates:
            continue
        wf = _sla_workflow(action, candidates)

        # a state may set its own reminder / escalation; 0 falls back to the workflow's
        sla = sla_for(wf, action.workflow_state)
        remind_days = sla["remind_days"]
        escalate_days = sla["escalate_days"]
        if not remind_days and not escalate_days:
            continue

        age_days = int((today - action.creation).total_seconds() / 86400)

        if escalate_days and age_days >= escalate_days:
            _send_sla_email(action, perm_map, wf, age_days, escalated=True, escalate_to=sla["escalate_to"])
        elif remind_days and age_days >= remind_days:
            _send_sla_email(action, perm_map, wf, age_days, escalated=False)


def _sla_workflow(action, candidates: list):
    """The workflow an open action belongs to, when its doctype has more than one.

    A doctype can carry several active workflows (per company, project, user...). Reading the
    last one listed, as this job used to, chased a document by another company's thresholds;
    get_workflow_name resolves the one the document actually runs under.
    """
    if len(candidates) == 1:
        return candidates[0]
    try:
        from permission_manager.permission_manager.workflow import get_workflow_name

        name = get_workflow_name(action.reference_doctype, action.reference_name)
    except Exception:
        name = None
    return next((w for w in candidates if w.name == name), candidates[-1])


def _send_sla_email(action, perm_map: dict, wf, age_days: int, escalated: bool, escalate_to=None):
    """Send a reminder or escalation email for a single overdue action."""
    doctype = action.reference_doctype
    docname = action.reference_name
    doc_link = f"{frappe.utils.get_url()}/app/{_safe_slug(doctype)}/{docname}"

    recipients = []
    if action.assigned_to:
        email = frappe.db.get_value("User", action.assigned_to, "email")
        if email:
            recipients.append(email)
    else:
        for p in perm_map.get(action.name, []):
            if p.approver_type == "Role":
                for u in frappe.utils.user.get_users_with_role(p.approver)[:10]:
                    email = frappe.db.get_value("User", u, "email")
                    if email:
                        recipients.append(email)
            elif p.approver_type == "User":
                email = frappe.db.get_value("User", p.approver, "email")
                if email:
                    recipients.append(email)

    if escalated:
        # the state's own "Escalate To", else the workflow's Escalation Email
        if escalate_to is None:
            escalate_to = [wf.escalation_email] if wf.escalation_email else []
        recipients.extend(escalate_to)

    if not recipients:
        return

    subject = (
        f"{'🔴 ESCALATED' if escalated else '⏰ Reminder'}: "
        f"Approval pending {age_days} days — {doctype} {docname}"
    )
    message = f"""
<p>An approval action has been pending for <strong>{age_days} days</strong> and requires your attention.</p>
<table style="border-collapse:collapse;width:100%;max-width:500px">
  <tr><td style="padding:6px;font-weight:bold">Document</td><td style="padding:6px">{doctype}: <a href="{doc_link}">{docname}</a></td></tr>
  <tr><td style="padding:6px;font-weight:bold">State</td><td style="padding:6px">{action.workflow_state}</td></tr>
  <tr><td style="padding:6px;font-weight:bold">Pending Since</td><td style="padding:6px">{age_days} days</td></tr>
</table>
<p style="margin-top:16px">
  <a href="{frappe.utils.get_url()}/app/pm-approval-inbox"
     style="background:#1a73e8;color:white;padding:10px 20px;border-radius:4px;text-decoration:none">
     Open Approval Inbox
  </a>
</p>
"""
    try:
        frappe.sendmail(
            recipients=list(set(recipients)),
            subject=subject,
            message=message,
            reference_doctype="PM Workflow Action",
            reference_name=action.name,
        )
    except Exception:
        frappe.log_error(f"PM Approval SLA: failed to send reminder for {action.name}")


def _hidden_doctypes() -> list:
    """Document types whose workflow asks not to appear on the Approvals page."""
    if not frappe.db.has_column("PM Workflow", "hide_from_approval_inbox"):
        return []
    # Deliberately not restricted to active workflows. Switching a workflow off does not
    # remove the actions it already created - Payment Request has three still open - so an
    # inactive workflow is exactly when the flag has to keep working. Requiring is_active here
    # meant ticking the box did nothing at all for it.
    return frappe.get_all(
        "PM Workflow",
        filters={"hide_from_approval_inbox": 1},
        pluck="document_type",
    ) or []


def _condition_holds(condition: str, doc) -> bool:
    """Would this transition be offered for this document?

    Conditions that read frappe.session are answered "yes": they depend on who is looking,
    and the chain is drawn for the document, not for the viewer. Evaluated the same way the
    engine evaluates them, so a chain never claims a step the engine would refuse.
    """
    if not condition:
        return True
    if "frappe.session" in condition:
        return True
    try:
        from permission_manager.permission_manager.workflow import get_workflow_safe_globals

        return bool(frappe.safe_eval(condition, get_workflow_safe_globals(), dict(doc=doc.as_dict())))
    except Exception:
        return False


def _shortest_path(edges: dict, start: str, targets: set) -> list:
    """Fewest steps from start to any target, following only the edges given."""
    if start in targets:
        return [start]
    seen, queue = {start}, [[start]]
    while queue:
        path = queue.pop(0)
        for nxt in sorted(edges.get(path[-1], [])):
            if nxt in seen:
                continue
            if nxt in targets:
                return path + [nxt]
            seen.add(nxt)
            queue.append(path + [nxt])
    return []


def _role_holders(roles) -> list:
    """Enabled users holding each role, so a stalled approval has a name to chase."""
    out = []
    for role in sorted({r for r in roles if r}):
        users = frappe.get_all(
            "Has Role", filters={"role": role, "parenttype": "User"}, pluck="parent"
        )
        people = []
        for u in sorted(set(users)):
            if u in ("Administrator", "Guest"):
                continue
            row = frappe.db.get_value("User", u, ["enabled", "full_name"], as_dict=True)
            if not row or not row.enabled:
                continue
            people.append({"user": u, "full_name": row.full_name or u.split("@")[0]})
        out.append({"role": role, "users": people, "count": len(people)})
    return out


@frappe.whitelist()
def get_document_lifecycle(doctype: str, docname: str) -> dict:
    """The approval chain this document actually travels, and where it has got to.

    Worked out per document rather than per workflow: most of these chains fork on the
    document itself - the journal template, the purchase approval group, the payment route -
    so listing every state of the workflow would show phases this document will never see.
    Conditions are evaluated against the document, and only the reachable path is returned.

    Deliberately a separate call, made when a row is expanded. Building it for every row of
    the inbox would mean loading every document on every refresh.
    """
    if not (doctype and docname):
        return {"chain": [], "roles": []}
    if not frappe.has_permission(doctype, "read", doc=docname):
        frappe.throw(_("Not permitted to read {0} {1}").format(doctype, docname), frappe.PermissionError)

    wf = frappe.db.get_value(
        "PM Workflow", {"document_type": doctype, "is_active": 1}, "name"
    )
    if not wf:
        if doctype == "Leave Application":
            # no workflow, but a leave still travels its employee's approval chain
            from permission_manager.permission_manager.ladder_approve.leave_application.api import (
                lifecycle,
            )

            return lifecycle(docname)
        return {"chain": [], "roles": []}

    doc = frappe.get_doc(doctype, docname)
    # The workflow names the field that carries its state. Reading a hard-coded `workflow_state`
    # found nothing on a document whose workflow keeps its state elsewhere (a request's `status`),
    # so its row opened with no current step and no "Who can act now".
    state_field = frappe.db.get_value("PM Workflow", wf, "workflow_state_field") or "workflow_state"
    current = doc.get(state_field) or ""

    states = frappe.get_all(
        "PM Workflow Document State", filters={"parent": wf},
        fields=["state", "doc_status"], order_by="idx asc",
    )
    finals = {s.state for s in states if cstr(s.doc_status) == "1"}

    transitions = frappe.get_all(
        "PM Workflow Transition", filters={"parent": wf},
        fields=["state", "action", "next_state", "allowed", "approver_type", "condition"],
        order_by="idx asc",
    )

    edges, roles_at = {}, {}
    for t in transitions:
        if (t.action or "").strip().lower().startswith("reject"):
            continue
        if not _condition_holds(t.condition, doc):
            continue
        edges.setdefault(t.state, set()).add(t.next_state)
        if t.approver_type in (None, "", "Role") and t.allowed:
            roles_at.setdefault(t.state, set()).add(t.allowed)

    if not finals:
        # a workflow that never submits anything (a request, say) has no submitting state: its end
        # is the state that every other step leads to and nothing leaves
        reached = {nxt for nexts in edges.values() for nxt in nexts}
        finals = {s for s in reached if not edges.get(s)}

    start = states[0].state if states else "Draft"
    behind = _shortest_path(edges, start, {current}) if current and current != start else [start]
    ahead = _shortest_path(edges, current or start, finals)
    chain_states = (behind or [current or start]) + (ahead[1:] if len(ahead) > 1 else [])

    # Who already acted, read from the document's own version history rather than from the
    # action records. An action's workflow_state is the state it was CREATED in - the stage the
    # person acted FROM - so listing it as though it were the outcome credited the wrong person:
    # "Shihab / Rejected" meant Shihab resent a rejected advice, not that he rejected it.
    # A Version row carries the move itself, from one state to the next, with who and when.
    done_by, events = {}, []
    for v in frappe.get_all(
        "Version",
        filters={"ref_doctype": doctype, "docname": docname},
        fields=["owner", "creation", "data"],
        order_by="creation asc",
    ):
        try:
            changed = frappe.parse_json(v.data).get("changed") or []
        except Exception:
            continue
        move = next((c for c in changed if c and c[0] == state_field), None)
        if not move:
            continue
        was, now = move[1] or "", move[2] or ""
        who = (frappe.db.get_value("User", v.owner, "full_name")
               or (v.owner or "").split("@")[0])
        events.append({
            "by": who,
            "user": v.owner or "",
            "role": "",
            "state": was,
            "to_state": now,
            "action": _("{0} to {1}").format(was or _("Draft"), now),
            "on": frappe.utils.format_datetime(v.creation, "dd/MM/yy HH:mm"),
        })
        # the person who moved a document INTO a state is the one who cleared the one before it
        if was:
            done_by[was] = who

    cur_idx = chain_states.index(current) if current in chain_states else 0
    # A document that has reached a submitting state is finished: marking that last step
    # "current" would draw it as still waiting on somebody.
    finished = current in finals or cint(doc.get("docstatus")) == 1
    chain = []
    for i, st in enumerate(chain_states):
        chain.append({
            "state": st,
            "status": "done" if (i < cur_idx or finished) else "current" if i == cur_idx else "upcoming",
            "roles": sorted(roles_at.get(st, [])),
            "by": done_by.get(st, ""),
            "final": st in finals,
        })

    pending_roles = roles_at.get(current, set())
    return {"chain": chain, "roles": _role_holders(pending_roles),
            "events": events, "current": current, "finished": bool(finished)}


# ─── Sent back: rejected, or returned for correction ──────────────────────────
# A document an approver sends back has nowhere to live. The approver's own action is Completed,
# the document reverts to a draft, and the inbox -- which lists OPEN actions -- stops mentioning
# it. On this site 17 such documents were sitting unseen (7 Journal Entries, 6 Purchase Invoices,
# 3 Purchase Orders, 1 Sales Invoice), plus 19 orphaned Open actions in a Rejected state with no
# assignee and no submitter, so they reached nobody's inbox either. The person who has to fix the
# document is the one person never told where it went.
#
# Which states count is read from the workflow rather than hardcoded: a transition flagged
# `is_return_for_correction`, or any transition whose action is Reject. On this site that resolves
# to "Rejected" for most doctypes and "Draft" for Stock Entry, which is why a Draft target has to
# prove the document really came back -- an untouched draft nobody ever submitted is not sent back.

_REJECT_ACTION = "Reject"


def sent_back_states() -> dict:
    """doctype -> set of states that mean "an approver sent this back"."""
    transition = frappe.qb.DocType("PM Workflow Transition")
    workflow = frappe.qb.DocType("PM Workflow")

    rows = (
        frappe.qb.from_(transition)
        .join(workflow)
        .on(workflow.name == transition.parent)
        .select(workflow.document_type, transition.next_state)
        .where(
            (workflow.is_active == 1)
            & transition.next_state.isnotnull()
            & (transition.next_state != "")
            & ((transition.is_return_for_correction == 1) | (transition.action == _REJECT_ACTION))
        )
        .distinct()
    ).run(as_dict=True)

    states: dict = {}
    for row in rows:
        states.setdefault(row.document_type, set()).add(row.next_state)
    return states


def _sent_back_reason(doctype: str, docname: str) -> dict:
    """Who sent it back, when, and what they said.

    The engine writes a Workflow comment carrying the reason (`apply_workflow` in
    permission_manager/workflow.py), and the action row carries who completed it. The comment is
    HTML, so it is stripped back to text -- a reason is worth showing, markup is not.
    """
    action = frappe.get_all(
        "PM Workflow Action",
        filters={"reference_doctype": doctype, "reference_name": docname, "status": "Completed"},
        fields=["completed_by", "completed_by_role", "modified"],
        order_by="modified desc",
        limit=1,
    )
    comment = frappe.get_all(
        "Comment",
        filters={"reference_doctype": doctype, "reference_name": docname, "comment_type": "Workflow"},
        fields=["content", "creation"],
        order_by="creation desc",
        limit=1,
    )

    by_user = action[0].completed_by if action else ""
    reason = ""
    if comment:
        text = frappe.utils.strip_html(comment[0].content or "").strip()
        # the engine writes either "↩ Returned for Correction by X ... ✏ Reason: ..." or, for a
        # plain state move, "⊙ Moved to Rejected 💬 Note: ...". Take what the approver typed.
        for marker in ("Reason:", "Note:"):
            _, separator, tail = text.partition(marker)
            if separator:
                text = tail
                break
        reason = text.strip()

    return {
        "sent_back_by": frappe.db.get_value("User", by_user, "full_name") or by_user or "",
        "sent_back_on": action[0].modified if action else None,
        "role": (action[0].completed_by_role if action else "") or "",
        "reason": reason[:280],
    }


@frappe.whitelist()
def get_sent_back_documents(all_users: int = 0, from_date: str = None, to_date: str = None,
                            limit: int = 200) -> list:
    """Documents an approver rejected or returned, waiting on the person who raised them.

    Scoped the way History is: your own by default, everybody's for a System Manager who asks.
    "Yours" means the original submitter -- `for_submitter` on the workflow action, which survives
    an owner overwritten by a bench-execute setup -- falling back to the document's owner.
    """
    user = frappe.session.user
    all_users = cint(all_users) and "System Manager" in frappe.get_roles(user)
    limit = min(cint(limit) or 200, MAX_HISTORY_ROWS)
    # Unlike History, there is no default window. A document rejected three months ago still has
    # to be corrected, and defaulting to the last 30 days hid exactly the ones most overdue: 8 of
    # the 17 outstanding on this site. A window applies only when the caller asks for one, and the
    # row count is bounded by `limit` regardless.
    window = _history_window(from_date, to_date) if not (_blank(from_date) and _blank(to_date)) else {}

    # Stock Entry is excluded here for the same reason the inbox excludes it: its approvals live
    # in the Warehouse Dashboard, and a storekeeper looking there should not have to look twice.
    hidden = set(_hidden_doctypes()) | {"Stock Entry"}
    rows = []

    for doctype, states in sent_back_states().items():
        if doctype in hidden or not frappe.db.table_exists(doctype):
            continue

        meta = frappe.get_meta(doctype)
        if not meta.get_field("workflow_state"):
            continue

        filters = dict({"workflow_state": ("in", list(states)), "docstatus": 0}, **window)
        fields = ["name", "owner", "modified", "workflow_state"]
        if meta.get_field("company"):
            fields.append("company")

        # get_LIST, never get_all: get_all forces ignore_permissions and would hand a branch-
        # restricted user every other branch's rejected documents
        queued = len(frappe.local.message_log)
        try:
            candidates = frappe.get_list(doctype, filters=filters, fields=fields,
                                         order_by="modified desc", limit=limit)
        except frappe.PermissionError:
            # A type this user may not read has no documents for them to see. Raising here
            # failed the whole list for every approver who lacks read on just one type (Sent
            # back was unavailable to all but System Managers). Skip the type, and drop the
            # "No permission" message the check queued so no stray popup follows.
            del frappe.local.message_log[queued:]
            continue

        for doc in candidates:
            history = frappe.get_all(
                "PM Workflow Action",
                filters={"reference_doctype": doctype, "reference_name": doc.name,
                         "status": "Completed"},
                fields=["for_submitter"],
                limit=1,
            )
            # a Draft target is also where a document that was never submitted sits; only one that
            # has been through the workflow and come back belongs here
            if not history:
                continue

            submitter = history[0].for_submitter or doc.owner
            if not all_users and submitter != user and doc.owner != user:
                continue

            reason = _sent_back_reason(doctype, doc.name)
            is_return = (doctype, doc.name) in _returns_among([(doctype, doc.name)])
            rows.append({
                "doctype": doctype,
                "transaction": transaction_label(doctype, is_return),
                "transaction_filter": transaction_filter_value(doctype, is_return),
                "docname": doc.name,
                "state": doc.workflow_state,
                "submitted_by": frappe.db.get_value("User", submitter, "full_name") or submitter,
                "days": max(date_diff(nowdate(), reason.get("sent_back_on") or doc.modified), 0),
                "doc_url": "/app/%s/%s" % (_safe_slug(doctype), doc.name),
                **reason,
            })

    rows.sort(key=lambda row: (-row["days"], row["docname"]))
    return rows[:limit]
