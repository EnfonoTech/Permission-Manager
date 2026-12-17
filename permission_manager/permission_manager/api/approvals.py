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
from frappe.utils import add_days, cint, cstr, date_diff, flt, getdate, now_datetime, nowdate

from permission_manager.permission_manager.api.bulk_read import batches, get_all_in
from permission_manager.permission_manager.api.cancelled_links import cancelled_links_of
from permission_manager.permission_manager.api.inbox_rules import (
    categorize,
    is_approval_step,
    is_negative_action,
    pick_bulk_actions,
    pick_transitions,
    read_move_comment,
    requires_comment,
    row_bucket,
    self_approval_blocked,
)


# ─── Helpers ──────────────────────────────────────────────────────────────────

_PRIORITY_WEIGHT = {"Critical": 0, "Urgent": 0, "High": 1, "Medium": 2, "Low": 3}
_VALID_PRIORITIES = set(_PRIORITY_WEIGHT.keys())


def _categorize(state: str, action_names: list) -> str:
    """Which heading a pending row sits under (see inbox_rules.categorize: the state is matched
    by whole word, so "Ready to pay" is no longer an acknowledgement)."""
    return categorize(state, action_names)


# ─── What the approver decides on: party, amount, company ─────────────────────
# Read in one query per doctype for every row on the page, by field NAME so any doctype that
# has the field contributes it. The first field the doctype has, in this order, is the one used.
_PARTY_FIELDS = (
    "customer_name", "supplier_name", "party_name", "employee_name",
    "customer", "supplier", "party", "employee", "title",
)
_AMOUNT_FIELDS = (
    "rounded_total", "grand_total", "total_debit", "paid_amount", "received_amount",
    "total_amount", "total_claimed_amount", "total_sanctioned_amount", "amount",
)
_CURRENCY_FIELDS = ("currency", "paid_from_account_currency", "paid_to_account_currency")


def _read_levels(meta):
    """The permission levels the current user may read on this doctype; None for no restriction."""
    if getattr(frappe.session, "user", None) == "Administrator":
        return None
    try:
        return {cint(level) for level in meta.get_permlevel_access("read", user=frappe.session.user)}
    except Exception:
        frappe.clear_last_message()
        return set()


def _doc_facts(pairs) -> dict:
    """(doctype, name) -> owner, company, party, amount, currency, attachment flag.

    One query per doctype, plus one for the attachments; never one per row. A doctype that
    cannot be read this way contributes nothing rather than failing the page.
    """
    by_doctype: dict = {}
    for doctype, docname in pairs:
        if doctype and docname:
            by_doctype.setdefault(doctype, set()).add(docname)

    facts: dict = {}
    company_currency: dict = {}
    for doctype, docnames in by_doctype.items():
        try:
            meta = frappe.get_meta(doctype)
        except Exception:
            continue
        levels = _read_levels(meta)

        def present(fieldname):
            # a virtual field has no column to select
            df = meta.get_field(fieldname)
            if not df or getattr(df, "is_virtual", 0) or df.fieldtype in ("Table", "Table MultiSelect"):
                return False
            return levels is None or not cint(df.get("permlevel")) or cint(df.get("permlevel")) in levels

        party_fields = [f for f in _PARTY_FIELDS if present(f)]
        amount_fields = [f for f in _AMOUNT_FIELDS if present(f)]
        currency_fields = [f for f in _CURRENCY_FIELDS if present(f)]
        fields = ["name", "owner", "creation", "docstatus"] + party_fields + amount_fields + currency_fields
        if present("company"):
            fields.append("company")
        names = list(docnames)
        try:
            rows = []
            for start in range(0, len(names), 500):
                rows += frappe.get_all(doctype, filters={"name": ["in", names[start:start + 500]]},
                                       fields=fields)
        except Exception:
            frappe.clear_last_message()
            continue
        for r in rows:
            party = next((cstr(r.get(f)) for f in party_fields if r.get(f)), "")
            # rounded_total is 0 where rounding is switched off: take the first amount that is set
            amount = next((flt(r.get(f)) for f in amount_fields if flt(r.get(f))), 0.0)
            currency = next((r.get(f) for f in currency_fields if r.get(f)), None)
            company = r.get("company") or ""
            if not currency and company:
                if company not in company_currency:
                    company_currency[company] = frappe.get_cached_value(
                        "Company", company, "default_currency") or ""
                currency = company_currency[company]
            facts[(doctype, r.name)] = frappe._dict(
                owner=r.owner or "", company=company, party=party,
                amount=amount, currency=currency or "", has_attachment=False,
                docstatus=cint(r.docstatus), creation=r.creation,
            )

    # Attachments are read on their own, so a doctype whose facts could not be read still knows
    # whether its documents carry a file. `attach_checked` says the answer is real: a button is
    # only locked for a missing file when the file query actually ran.
    for doctype, docnames in by_doctype.items():
        names = list(docnames)
        try:
            attached = set()
            for start in range(0, len(names), 500):
                for f in frappe.get_all(
                    "File",
                    filters={"attached_to_doctype": doctype,
                             "attached_to_name": ["in", names[start:start + 500]]},
                    fields=["attached_to_name"],
                ):
                    attached.add(f.attached_to_name)
        except Exception:
            frappe.clear_last_message()
            continue
        for name in names:
            fact = facts.setdefault((doctype, name), frappe._dict(
                owner="", company="", party="", amount=0.0, currency="", docstatus=None, creation=None))
            fact.has_attachment = name in attached
            fact.attach_checked = True
    return facts


# A document with no company field (a customer, a supplier, an item, a request to change one) can still belong to one
# company or to several, and the page opens on one company. Which ones is the rule of the app that owns the document, so
# it is asked for. An app answers by naming a function in its hooks.py:
#
#     pm_document_companies = ["their_app.their_module.their_resolver"]
#
# resolver(doctype, names) -> None | {name: [company, ...]}, where None means "not mine" and a name left out has none.
COMPANIES_HOOK = "pm_document_companies"


def _document_companies(facts: dict) -> dict:
    """(doctype, name) -> the companies a document is listed under.

    Its own company where it has one, else what the hook answers. An empty list means nobody knows: the page
    lists such a document under every company, because a decision that is waiting must never drop out of sight.
    """
    companies = {key: [fact.company] if fact.get("company") else [] for key, fact in facts.items()}
    asked: dict = {}
    for (doctype, docname), known in companies.items():
        if not known:
            asked.setdefault(doctype, []).append(docname)
    if not asked:
        return companies
    for method in frappe.get_hooks(COMPANIES_HOOK) or []:
        for doctype, names in asked.items():
            try:
                # a batch at a time, so the app that answers never has to build a long list either
                answer = {}
                for batch in batches(names):
                    answer.update(frappe.get_attr(method)(doctype, batch) or {})
            except Exception:
                # a broken answer costs the company label, never the page
                frappe.log_error(title=f"Permission Manager: {method} failed")
                continue
            for docname in names:
                known = companies[(doctype, docname)]
                known.extend(c for c in answer.get(docname) or [] if c and c not in known)
    return companies


def _full_names(users) -> dict:
    users = {u for u in users if u}
    if not users:
        return {}
    return {
        u.name: (u.full_name or u.name.split("@")[0])
        for u in get_all_in("User", users, fields=["name", "full_name"])
    }


def _format_amount(amount, currency) -> str:
    if not flt(amount):
        return ""
    try:
        return frappe.utils.fmt_money(amount, currency=currency or None)
    except Exception:
        return cstr(amount)


def _transition_eligible(t, act, user: str, roles: set) -> bool:
    """Mirror of workflow.get_allowed_transitions_for_user for one action row, without loading
    the document. The engine stays the authority; this only decides which buttons to draw."""
    if cint(t.get("use_approver_matrix")):
        if act.get("assigned_to"):
            return act.get("assigned_to") == user
        return bool(t.get("matrix_fallback_role")) and t.get("matrix_fallback_role") in roles
    if t.get("approver_type") == "User":
        return t.get("allowed") == user
    if t.get("approver_type") == "Role":
        return bool(t.get("allowed")) and t.get("allowed") in roles
    # the engine honours only Role and User rows
    return False


def _condition_check(doctype: str, docname: str):
    """holds(transition) for one document, answered as the engine answers it for the current user.

    The document is loaded once, and only when a condition actually has to be read. If it cannot
    be answered the button stays: the engine still decides on the click, and says what is wrong.
    """
    loaded: list = []

    def holds(transition) -> bool:
        from permission_manager.permission_manager.workflow import is_transition_condition_satisfied

        try:
            if not loaded:
                loaded.append(frappe.get_doc(doctype, docname))
            return bool(is_transition_condition_satisfied(transition, loaded[0]))
        except Exception:
            frappe.clear_last_message()
            return True

    return holds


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
            for row in get_all_in(doctype, docnames, filters={"is_return": 1}, fields=["name"]):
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
            for r in get_all_in(dt, names, fields=["name", "docstatus", "creation"]):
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


def _may_read(doctype: str, docname: str, user: str = None) -> bool:
    """What the form asks before it shows a document: read permission on this very document.

    A question that cannot be answered is a "no": the page must never describe a document to
    somebody it could not establish may open it.
    """
    try:
        user = user or frappe.session.user
        if user == "Administrator":
            return True
        doc = frappe.get_cached_doc(doctype, docname)
        return bool(frappe.has_permission(doctype, "read", doc=doc, user=user))
    except Exception:
        frappe.clear_last_message()
        return False


def _documents_user_can_open(pairs, user: str = None) -> set:
    """The (doctype, name) pairs, out of those given, that the current user (or `user`) may open.

    Two passes. First `frappe.get_list`, never `get_all`: one query per doctype applies the role
    permissions, User Permissions on the document's own fields and permission_query_conditions,
    and throws most of what is not theirs away cheaply. Then each survivor is asked as the form
    asks (`_may_read`), because the list query does not apply a restriction on a LINE (a cost
    centre, branch or warehouse on a child row) or a has_permission hook, and rows with buttons
    were shown for documents that would not open.

    A doctype the user has no read on at all contributes nothing. A list query that fails for any
    other reason leaves every name to the second pass, which decides.
    """
    by_doctype: dict = {}
    for doctype, docname in pairs:
        if doctype and docname:
            by_doctype.setdefault(doctype, set()).add(docname)

    openable: set = set()
    as_user = {"user": user} if user else {}
    for doctype, docnames in by_doctype.items():
        names = list(docnames)
        try:
            for start in range(0, len(names), 500):
                for name in frappe.get_list(
                    doctype,
                    filters={"name": ["in", names[start:start + 500]]},
                    pluck="name",
                    limit_page_length=0,
                    **as_user,
                ):
                    openable.add((doctype, name))
        except frappe.PermissionError:
            frappe.clear_last_message()
        except Exception:
            frappe.clear_last_message()
            openable |= {(doctype, n) for n in names}
    return {(doctype, name) for doctype, name in openable if _may_read(doctype, name, user)}


def _start_states(workflow_names, doctype_of: dict) -> dict:
    """workflow -> the states a document is in while it is still its author's: the first state,
    and the ones an approver sends it back to."""
    start: dict = {name: set() for name in workflow_names}
    if not start:
        return start
    try:
        first: dict = {}
        for row in frappe.get_all(
            "PM Workflow Document State",
            filters={"parent": ["in", list(start)]},
            fields=["parent", "state", "idx"],
            order_by="idx asc",
        ):
            if row.parent not in first or cint(row.idx) < first[row.parent][0]:
                first[row.parent] = (cint(row.idx), row.state)
        for name, (_idx, state) in first.items():
            start.setdefault(name, set()).add(state)
        sent_back = sent_back_states()
        for name in start:
            start[name] |= sent_back.get(doctype_of.get(name), set())
    except Exception:
        # unknown start states only mean fewer rows are called drafts, never more are hidden
        frappe.clear_last_message()
    return start


def _strip_document(row: dict) -> dict:
    """What is left of a row for somebody who may not open the document: which one it is."""
    row.update({
        "bucket": "no_access", "party": "", "amount": 0, "amount_display": "", "company": "",
        "companies": [], "creator": "", "creator_user": "", "holder": "", "waiting_with": "", "covering_for": "",
        "has_attachment": False, "available_actions": [], "action_meta": {}, "cancelled_links": [],
        "bulk_approve": "", "bulk_reject": "",
    })
    return row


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

    try:
        rows = leaves_waiting_on(user)
    except Exception:
        # HRMS is optional for this app: without it there is no leave to wait on, and asking took
        # the whole approvals page down with a missing-table error.
        if not frappe.db.table_exists("Leave Application"):
            frappe.clear_last_message()
            return []
        raise
    if not rows:
        return []

    now = now_datetime()
    items = []
    facts = _doc_facts(("Leave Application", r.name) for r in rows)
    for r in rows:
        approve = APPROVE_ACTIONS[0] if r.final else APPROVE_ACTIONS[1]
        # Administrator sees leaves held by other people: say whose they are. Your own need no name.
        holder = ""
        if r.leave_approver and r.leave_approver != user:
            holder = (frappe.db.get_value("User", r.leave_approver, "full_name")
                      or r.leave_approver.split("@")[0])
        days = int((now - r.creation).total_seconds() / 86400)
        fact = facts.get(("Leave Application", r.name)) or frappe._dict()
        actions = [approve, REJECT_ACTION]
        # a leave cannot be rejected without saying why, here or on the form
        meta = {a: {"requires_comment": a == REJECT_ACTION, "requires_attachment": False,
                    "attachment_missing": False, "is_return": False, "self_blocked": False}
                for a in actions}
        picks = pick_bulk_actions(actions, meta)
        items.append({
            # the chain moves on `leave_approver`, with no action row to date it by: it has been
            # waiting since the application was raised
            "waiting_days": days,
            "doc_days": days,
            "waiting_since": frappe.utils.format_datetime(r.creation, "dd/MM/yy HH:mm"),
            "party": fact.get("party") or "",
            "amount": 0,
            "amount_display": "",
            "company": fact.get("company") or "",
            "action_meta": meta,
            "bulk_approve": picks["approve"],
            "bulk_reject": picks["reject"],
            "covering_for": "",
            "has_attachment": bool(fact.get("has_attachment")),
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

    for item in ladder:
        item["bucket"] = "decide"
    grouped = {g["label"]: list(g["items"]) for g in data["groups"]}
    grouped.setdefault("Approval Pending", []).extend(ladder)
    for items in grouped.values():
        items.sort(key=lambda x: (_PRIORITY_WEIGHT.get(x["priority"], 3), -x["days"]))

    category_order = ["Approval Pending", "Decision Pending", "Acknowledgement Pending"]
    return {
        "groups": [{"label": cat, "items": grouped[cat]} for cat in category_order if cat in grouped],
        "total": data["total"] + len(ladder),
        "needs_you": data.get("needs_you", 0) + len(ladder),
        "others": data.get("others", []),
    }


def _nothing_pending() -> dict:
    return {"groups": [], "total": 0, "needs_you": 0, "others": []}


def _pm_pending_approvals() -> dict:
    """
    Return all open PM Workflow Actions where the current user is the approver.

    Response shape:
    {
        "total": int,          # rows in groups
        "needs_you": int,      # of those, the ones waiting on this user (bucket "decide")
        "groups": [
            {
                "label": "Approval Pending",
                "items": [ { ... , "bucket": "decide" | "forwarded" }, ... ]
            },
            ...
        ],
        "others": [ { ... , "bucket": "prepare" | "blocked" | "no_access" }, ... ]
    }

    `groups` holds only what waits on the user and what they forwarded; drafts, rows with nothing
    to press and documents they may not open are kept apart so they are never counted as waiting.
    """
    if not frappe.db.table_exists("PM Workflow Action"):
        return _nothing_pending()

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

    action_fields = [
        "name", "reference_doctype", "reference_name", "status",
        "workflow_state", "assigned_to", "for_submitter", "creation", "priority",
        "is_adhoc", "adhoc_for", "return_to_originator",
        # on a Forwarded row this holds the user who forwarded it
        "completed_by",
    ]
    if frappe.db.has_column("PM Workflow Action", "is_reassigned"):
        action_fields.append("is_reassigned")

    actions = frappe.get_all(
        "PM Workflow Action",
        # Stock Entry approvals are shown ONLY in the Warehouse Dashboard,
        # not this general inbox (per ops request 2026-07-22).
        filters={"status": ["in", ["Open", "Forwarded"]],
                 "reference_doctype": ["not in", ["Stock Entry"] + hidden]},
        fields=action_fields,
    )
    if not actions:
        return _nothing_pending()

    # Drop actions whose reference document has left the status its waiting state carries
    # (a draft-state action on a document since submitted, or anything since cancelled): they
    # cannot be applied and only confuse approvers. A submitted document waiting in a
    # submitted-status state (a cancellation request) stays.
    actions = _only_pending_docs(actions)
    if not actions:
        return _nothing_pending()

    # ── Step 2: load permitted_roles for all actions ───────────────────────────
    # Every open action on the site, so a batch at a time: past about 5,000 names one query is
    # refused, and the page then loads for nobody (see bulk_read).
    perm_rows = get_all_in(
        "PM Workflow Action Permitted Role",
        [a.name for a in actions],
        in_field="parent",
        fields=["parent", "approver_type", "approver"],
    )
    perms_map: dict = {}
    for p in perm_rows:
        perms_map.setdefault(p.parent, []).append(p)

    # An ad-hoc (forwarded) action deliberately carries NO permitted_roles of its own — that
    # child table is an authorisation surface, not a label, and populating it would hand every
    # holder of the role read access plus the ability to close the ad-hoc action. The role slot
    # an ad-hoc approver stands in belongs to the action it was forwarded from, so borrow the
    # label from there. Read in bulk, no N+1.
    adhoc_parents = [a.adhoc_for for a in actions if a.get("is_adhoc") and a.get("adhoc_for")]
    parent_role_map: dict = {}
    if adhoc_parents:
        for p in get_all_in(
            "PM Workflow Action Permitted Role",
            adhoc_parents,
            in_field="parent",
            filters={"approver_type": "Role"},
            fields=["parent", "approver"],
        ):
            parent_role_map.setdefault(p.parent, p.approver)

    # Who is holding each Forwarded action — its open ad-hoc child. Read in bulk.
    forwarded_names = [a.name for a in actions if a.status == "Forwarded"]
    holder_of_forwarded: dict = {}
    if forwarded_names:
        for child in get_all_in(
            "PM Workflow Action",
            forwarded_names,
            in_field="adhoc_for",
            filters={"status": "Open"},
            fields=["adhoc_for", "assigned_to"],
        ):
            if child.assigned_to:
                holder_of_forwarded.setdefault(child.adhoc_for, child.assigned_to)

    # ── Step 3: filter to actions I can act on ─────────────────────────────────
    my_actions = []
    is_admin = user == "Administrator"
    # actions that reached me ONLY because I hold a role they were offered to (see Step 3b)
    by_role_only: set = set()
    # actions that reached me only because I am covering for an absent approver who holds the
    # role: action name -> (role, [absent approvers])
    by_cover: dict = {}

    from permission_manager.permission_manager.api.approver_away import delegated_roles

    covered_cache: dict = {}

    def _covered(doctype):
        if doctype not in covered_cache:
            try:
                covered_cache[doctype] = delegated_roles(user, doctype)
            except Exception:
                covered_cache[doctype] = {}
        return covered_cache[doctype]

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
            # Not mine by my own roles: am I covering for somebody away who holds one? Only an
            # action open to a role (not pinned to a named person) can be covered.
            if not is_mine and not act.assigned_to and act.status == "Open":
                covered = _covered(act.reference_doctype)
                for p in perms_map.get(act.name, []):
                    if p.approver_type == "Role" and p.approver in covered:
                        is_mine = True
                        role_id = p.approver
                        by_role_only.add(act.name)
                        by_cover[act.name] = (p.approver, covered[p.approver])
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
    # A role-routed row for a document the user may not open is not theirs: dropped. One pinned to
    # this very user (the approver matrix, a reassignment, an ad-hoc forward, a forward they made)
    # was a deliberate choice of a named person, and quietly dropping it would leave a document
    # waiting on nobody -- it stays, saying only which document it is (see _strip_document).
    openable: set = set()
    if my_actions and not is_admin:
        openable = _documents_user_can_open(
            (a.reference_doctype, a.reference_name) for a in my_actions
        )
        my_actions = [
            a for a in my_actions
            if a.name not in by_role_only or (a.reference_doctype, a.reference_name) in openable
        ]

    # ── Step 3c: a substitute reaches no further than the person they cover for ─
    # The absent approver must be able to open the document too, the same rule the engine applies
    # before it lets a substitute act. One list query per absent approver and doctype.
    covering_for: dict = {}
    if by_cover:
        kept = []
        openable_by: dict = {}
        # never on a document the absent approver raised (see approver_away.covering_for_doc)
        covered_owner: dict = {}
        by_dt: dict = {}
        for a in my_actions:
            if a.name in by_cover:
                by_dt.setdefault(a.reference_doctype, set()).add(a.reference_name)
        for dt, names_ in by_dt.items():
            for r in get_all_in(dt, names_, fields=["name", "owner"]):
                covered_owner[(dt, r.name)] = r.owner
        for a in my_actions:
            if a.name not in by_cover:
                kept.append(a)
                continue
            _role, originals = by_cover[a.name]
            key = (a.reference_doctype, a.reference_name)
            raised_by = {covered_owner.get(key), a.for_submitter} - {None, ""}
            for original in originals:
                if original in raised_by:
                    continue
                if original not in openable_by:
                    openable_by[original] = _documents_user_can_open(
                        [(x.reference_doctype, x.reference_name)
                         for x in my_actions if x.name in by_cover],
                        user=original,
                    )
                if key in openable_by[original]:
                    covering_for[a.name] = original
                    kept.append(a)
                    break
        my_actions = kept

    if not my_actions:
        return _nothing_pending()

    # ── Step 4: bulk-load PM Workflow transitions for relevant doctypes ─────────
    unique_doctypes = list({a.reference_doctype for a in my_actions})

    workflows = frappe.get_all(
        "PM Workflow",
        filters={"document_type": ["in", unique_doctypes], "is_active": 1},
        fields=["name", "document_type"],
    )
    wfs_by_doctype: dict = {}
    for wf in workflows:
        wfs_by_doctype.setdefault(wf.document_type, []).append(wf.name)

    transitions_all = (
        frappe.get_all(
            "PM Workflow Transition",
            filters={"parent": ["in", [wf.name for wf in workflows]]},
            fields=["parent", "idx", "state", "action", "next_state", "allowed", "approver_type",
                    "use_approver_matrix", "matrix_fallback_role", "allow_self_approval",
                    "require_attachment", "require_comment", "is_return_for_correction",
                    "condition"],
            order_by="idx asc",
        )
        if workflows
        else []
    )
    # (workflow, state) -> its transitions, in the order the engine reads them
    by_wf_state: dict = {}
    for t in transitions_all:
        by_wf_state.setdefault((t.parent, t.state), []).append(t)

    def _workflow_of(act):
        names = wfs_by_doctype.get(act.reference_doctype) or []
        if len(names) <= 1:
            return names[0] if names else None
        # Several active workflows for one doctype (one per company, say): ask the engine which
        # one this document runs under, rather than take whichever the database listed last.
        try:
            from permission_manager.permission_manager.workflow import get_workflow_name

            name = get_workflow_name(act.reference_doctype, act.reference_name)
        except Exception:
            frappe.clear_last_message()
            name = None
        return name if name in names else names[0]

    start_states = _start_states(
        [wf.name for wf in workflows], {wf.name: wf.document_type for wf in workflows}
    )

    # ── Step 5: enrich every action ────────────────────────────────────────────
    today_dt = now_datetime()
    results  = []
    # which of the referenced documents are returns, one query per doctype rather than per row
    returns = _returns_among((a.reference_doctype, a.reference_name) for a in my_actions)
    # owner, party, amount, company and attachments: one query per doctype, not per row
    facts = _doc_facts((a.reference_doctype, a.reference_name) for a in my_actions)
    companies = _document_companies(facts)
    # a draft linking to something cancelled cannot be saved, so it can be neither approved nor rejected
    broken = cancelled_links_of((a.reference_doctype, a.reference_name) for a in my_actions)
    names = _full_names(
        {a.for_submitter for a in my_actions}
        | {f.owner for f in facts.values()}
        | {a.assigned_to for a in my_actions}
        | set(holder_of_forwarded.values())
        | set(covering_for.values())
    )

    def _name(u):
        return names.get(u) or (u.split("@")[0] if u else "")

    for act in my_actions:
        doctype = act.reference_doctype
        docname = act.reference_name
        state   = act.workflow_state or ""
        fact    = facts.get((doctype, docname)) or frappe._dict()
        dead_links = broken.get((doctype, docname)) or []

        # Priority stamped on the action record at creation time
        priority = act.priority if act.priority in _VALID_PRIORITIES else "Medium"

        creator_user = act.for_submitter or fact.get("owner") or ""
        creator = _name(creator_user)

        # Holder — who this action is currently assigned to. A Forwarded action is not held by
        # its own assignee any more: it is held by the ad-hoc approver it was forwarded to, so
        # the row says who to chase.
        is_waiting = act.status == "Forwarded"
        holder_user = holder_of_forwarded.get(act.name) if is_waiting else act.assigned_to
        holder = _name(holder_user)

        # Two clocks. The document's age is how long ago it was raised; the time on THIS desk
        # starts when the action row was created, i.e. when the document reached this stage.
        # A document raised 40 days ago that arrived today is not 40 days overdue with you.
        dated_on = act.get("doc_creation") or act.creation
        doc_days = int((today_dt - dated_on).total_seconds() / 86400) if dated_on else 0
        waiting_days = int((today_dt - act.creation).total_seconds() / 86400) if act.creation else doc_days

        # Available transitions: the ones the engine would let THIS user perform from the state,
        # so a role that may only approve is not offered somebody else's escalation. If none is
        # theirs -- a workflow edited since the action was created -- nothing is offered: the
        # engine would refuse the click. Conditions are then applied as the engine applies them,
        # so each button describes the branch the document would take.
        wf_name     = _workflow_of(act)
        state_trans = by_wf_state.get((wf_name, state), []) if wf_name else []
        if is_admin or act.get("is_adhoc") or cint(act.get("is_reassigned")):
            eligible = state_trans
        else:
            roles = set(user_roles)
            if act.name in by_cover:
                roles.add(by_cover[act.name][0])
            eligible = [t for t in state_trans if _transition_eligible(t, act, user, roles)]

        avail_all: list = []
        action_meta: dict = {}
        holds = None if is_admin else _condition_check(doctype, docname)
        for t in pick_transitions(eligible, holds):
            avail_all.append(t.action)
            needs_file = bool(cint(t.require_attachment))
            action_meta[t.action] = {
                "requires_comment":    requires_comment(t.action, t),
                "requires_attachment": needs_file,
                "attachment_missing":  bool(needs_file and fact.get("attach_checked")
                                           and not fact.get("has_attachment")),
                "is_return":           bool(cint(t.is_return_for_correction)),
                "is_negative":         is_negative_action(t.action),
                "self_blocked":        self_approval_blocked(t, user, fact.get("owner")),
                "cancelled_link":      bool(dead_links),
                "next_state":          t.next_state or "",
            }

        # A waiting row offers no buttons: the document is out with somebody else, and acting on
        # it from here would race the person holding it.
        avail_actions = [] if is_waiting else avail_all
        state_roles   = [t.allowed for t in state_trans if t.approver_type == "Role" and t.allowed]
        role_id       = act.get("role_id") or (state_roles[0] if state_roles else "")
        # categorise on what the state can do, not on the emptied button list
        category      = _categorize(state, [t.action for t in state_trans if t.action])

        # An ad-hoc reviewer forwarded with "return to me" gives input only, so nothing on the row
        # can be pressed in bulk.
        input_only = bool(act.get("is_adhoc") and act.get("return_to_originator"))
        picks = ({"approve": "", "reject": ""} if (is_waiting or input_only)
                 else pick_bulk_actions(avail_actions, action_meta))

        is_return = (doctype, docname) in returns

        bucket = row_bucket(
            avail_all, action_meta, state_is_start=state in start_states.get(wf_name, set()),
            docstatus=cint(fact.get("docstatus")), is_waiting=is_waiting, input_only=input_only,
            is_adhoc=bool(act.get("is_adhoc")),
        )

        results.append({
            "bucket":            bucket,
            "waiting_days":      waiting_days,
            "doc_days":          doc_days,
            "waiting_since":     frappe.utils.format_datetime(act.creation, "dd/MM/yy HH:mm")
                                 if act.creation else "",
            "party":             fact.get("party") or "",
            "amount":            flt(fact.get("amount")),
            "amount_display":    _format_amount(fact.get("amount"), fact.get("currency")),
            "company":           fact.get("company") or "",
            # every company the row is listed under; none = all of them
            "companies":         companies.get((doctype, docname)) or [],
            "action_meta":       action_meta,
            "cancelled_links":   dead_links,
            "bulk_approve":      picks["approve"],
            "bulk_reject":       picks["reject"],
            "covering_for":      _name(covering_for.get(act.name)) if act.name in covering_for else "",
            "has_attachment":    bool(fact.get("has_attachment")),
            "creator_user":      creator_user,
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
            # time on this desk: what the badge, the overdue count and the sort go by
            "days":              waiting_days,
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

    # ── Step 6: keep what waits apart from what does not, then sort and group ──
    listed, others = [], []
    pinned_to_me = {a.name for a in my_actions if a.assigned_to == user}
    for r in results:
        if not is_admin and (r["doctype"], r["docname"]) not in openable:
            others.append(_strip_document(r))
        elif r["bucket"] in ("decide", "forwarded"):
            listed.append(r)
        elif r["bucket"] == "prepare":
            others.append(r)
        elif r["bucket"] == "blocked" and (is_admin or r["name"] in pinned_to_me):
            # named for them but nothing to press: somebody has to hear about it
            others.append(r)

    category_order = ["Approval Pending", "Decision Pending", "Acknowledgement Pending"]
    grouped: dict  = {}
    for r in listed:
        grouped.setdefault(r["category"], []).append(r)

    def _order(x):
        return (_PRIORITY_WEIGHT.get(x["priority"], 3), -x["days"])

    for items in grouped.values():
        items.sort(key=_order)
    others.sort(key=_order)

    return {
        "groups": [
            {"label": cat, "items": grouped[cat]}
            for cat in category_order
            if cat in grouped
        ],
        "total": len(listed),
        "needs_you": sum(1 for r in listed if r["bucket"] == "decide"),
        "others": others,
    }


# ─── Quick action from inbox ──────────────────────────────────────────────────

@frappe.whitelist()
def quick_apply_workflow_action(
    doctype: str, docname: str, action: str, comment: str = "", priority: str = None,
    expected_state: str = None, enforce_reason: int = 0,
) -> dict:
    """Apply a PM Workflow transition directly from the Approval Inbox.

    `priority` is applied only when the caller really chose one. Defaulting it to Medium
    overwrote the priority configured on the next step with Medium after every approval, so the
    "high priority" count stopped meaning anything.

    `expected_state` is the state the row on screen showed. When somebody else has moved the
    document since, the caller is told who and where to, instead of a bare "Invalid Workflow
    Action" -- the usual outcome of two people holding the same role queue.

    `enforce_reason` (sent by the approvals page) refuses a reject or return with no comment,
    before anything moves, the same rule the page applies in its dialog.
    """
    comment = (comment or "").strip()
    if doctype == "Leave Application":
        # a leave on the employee approval chain has no PM Workflow Action: the buttons on its
        # row are the chain's own steps (None back means this action is not one of them)
        from permission_manager.permission_manager.ladder_approve.leave_application.api import (
            apply_inbox_action,
        )

        message = apply_inbox_action(docname, action, comment)
        if message is not None:
            return {"success": True, "docname": docname, "action": action, "message": message}

    from permission_manager.permission_manager.workflow import (
        apply_workflow,
        get_transitions,
        get_workflow,
    )

    doc = frappe.get_doc(doctype, docname)
    # before anything about the document is said back to the caller
    doc.check_permission("read")
    workflow = get_workflow(doctype, docname)
    current = doc.get(workflow.workflow_state_field) or ""

    if expected_state and current != expected_state:
        moved_by = frappe.get_all(
            "PM Workflow Action",
            filters={"reference_doctype": doctype, "reference_name": docname,
                     "workflow_state": expected_state, "status": "Completed"},
            fields=["completed_by"], order_by="modified desc", limit=1,
        )
        who = frappe.utils.get_fullname(moved_by[0].completed_by) if moved_by and moved_by[0].completed_by else ""
        frappe.throw(
            _("{0} has already moved on to {1}{2}. Refresh the list.").format(
                docname, frappe.bold(current or _("another state")),
                (" " + _("by {0}").format(who)) if who else "",
            ),
            title=_("Already handled"),
        )

    if cint(enforce_reason) and not comment:
        # the transition the engine will take: where one action branches on a condition, the
        # first row listed may not be it
        transition = next(
            (t for t in get_transitions(doc, workflow.name) if t.action == action), None
        )
        if not transition:
            # the engine offers nothing (an input-only reviewer, say): the configured row still
            # says whether this action asks for a reason
            transition = frappe.db.get_value(
                "PM Workflow Transition",
                {"parent": workflow.name, "state": current, "action": action},
                ["require_comment", "is_return_for_correction"],
                as_dict=True,
            )
        if requires_comment(action, transition):
            frappe.throw(_("Give a reason for {0}: it is sent to the person who raised {1}.").format(
                frappe.bold(_(action)), docname), title=_("Reason required"))

    apply_workflow(doc.as_dict(), action, comment or None, priority or None)
    return {"success": True, "docname": docname, "action": action}


# ─── Approval history (what the current user has already acted on) ────────────

_HISTORY_FIELDS = [
    "name", "reference_doctype", "reference_name",
    "workflow_state", "completed_by", "completed_by_role", "modified",
    "for_submitter", "creation",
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

    # only documents this user may open
    visible = _documents_user_can_open((r.reference_doctype, r.reference_name) for r in rows)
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


def _state_fields() -> dict:
    """doctype -> the field its active workflow keeps the state in."""
    try:
        return {
            w.document_type: w.workflow_state_field or "workflow_state"
            for w in frappe.get_all("PM Workflow", filters={"is_active": 1},
                                    fields=["document_type", "workflow_state_field"])
        }
    except Exception:
        frappe.clear_last_message()
        return {}


def _moves_made(pairs) -> dict:
    """((doctype, name), user) -> what that user did to that document, oldest first, from the notes
    the engine writes: what happened, what they said, and when."""
    by_doctype: dict = {}
    for doctype, docname in pairs:
        by_doctype.setdefault(doctype, set()).add(docname)
    out: dict = {}
    for doctype, docnames in by_doctype.items():
        names = list(docnames)
        for start in range(0, len(names), 500):
            for c in frappe.get_all(
                "Comment",
                filters={"reference_doctype": doctype, "comment_type": "Workflow",
                         "reference_name": ["in", names[start:start + 500]]},
                fields=["reference_doctype", "reference_name", "owner", "creation", "content"],
                order_by="creation asc",
            ):
                outcome, note = read_move_comment(c.content)
                if outcome:
                    out.setdefault(((c.reference_doctype, c.reference_name), c.owner), []).append(
                        frappe._dict(outcome=outcome, note=note[:280], on=c.creation))
    return out


def _move_of(moves: list, opened) -> dict:
    """The move that closed the action opened at `opened`: the first one made from then on."""
    if opened:
        for move in moves:
            if move.on >= opened:
                return move
    return moves[-1] if moves else frappe._dict()


def _shape_history(rows, all_users=False):
    """Turn action records into display rows.

    Names and current document states are fetched in bulk. Doing it per row cost two queries
    each - four hundred for a normal page, a thousand once a System Manager asks for everyone's
    - and that, not the row count, is what made the tab slow.
    """
    users = {r.completed_by for r in rows if r.completed_by}
    users |= {r.get("for_submitter") for r in rows if r.get("for_submitter")}
    pairs = {(r.reference_doctype, r.reference_name) for r in rows}
    # party, amount and what was said are only for somebody who may open the document today
    readable = _documents_user_can_open(pairs) if pairs else set()
    facts = _doc_facts(readable) if readable else {}
    moves = _moves_made(pairs)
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
    state_fields = _state_fields()
    for dt, docnames in by_doctype.items():
        try:
            field = state_fields.get(dt, "workflow_state")
            if not frappe.get_meta(dt).has_field(field):
                continue
            for d in frappe.get_all(dt, filters={"name": ["in", list(docnames)]},
                                    fields=["name", field]):
                current[(dt, d.name)] = d.get(field) or ""
        except Exception:
            # a doctype that has since been removed should not take the whole tab down
            continue

    returns = _returns_among((r.reference_doctype, r.reference_name) for r in rows)

    out = []
    for r in rows:
        key = (r.reference_doctype, r.reference_name)
        is_return = key in returns
        fact = facts.get(key) or frappe._dict()
        move = _move_of(moves.get((key, r.completed_by)) or [], r.get("creation"))
        row = {
            "party": fact.get("party") or "",
            "amount_display": _format_amount(fact.get("amount"), fact.get("currency")),
            "outcome": move.get("outcome") or "",
            "note": (move.get("note") or "") if key in readable else "",
            "name": r.name,
            "doctype": r.reference_doctype,
            "transaction": transaction_label(r.reference_doctype, is_return),
            "transaction_filter": transaction_filter_value(r.reference_doctype, is_return),
            "docname": r.reference_name,
            "action_state": r.workflow_state,
            "current_state": current.get(key, "") if key in readable else "",
            "role": r.completed_by_role or ("Direct" if r.completed_by else "—"),
            "completed_by": names.get(r.completed_by, "") if r.completed_by else "",
            # rows closed before this release were never re-stamped: the note says when it was done
            "date": frappe.utils.format_datetime(move.get("on") or r.modified, "dd/MM/yy HH:mm"),
            "doc_url": "/app/%s/%s" % (_safe_slug(r.reference_doctype), r.reference_name),
            "event_count": cint(r.get("event_count") or 1),
        }
        if all_users:
            row["submitted_by"] = names.get(r.get("for_submitter"), r.get("for_submitter") or "")
        out.append(row)
    return out


# ─── Approval analytics ───────────────────────────────────────────────────────

#: The page's "overdue" tile, and how many of the oldest rows it lists.
_OVERDUE_DAYS = 30
_LONGEST_PENDING = 10


@frappe.whitelist()
def get_approval_analytics() -> dict:
    """
    Return analytics data for the approval inbox:
    - Average cycle time (days) per DocType
    - Volume by DocType (last 90 days)
    - Longest pending items
    - Approver activity (top 10 by completions in last 30 days)

    The whole site is for a System Manager only, the same line History draws. Everybody else gets
    their own work: the reads below skip permissions, so answering everyone with the site's rows
    showed every user other companies' document numbers and a ranking of their colleagues.
    `scope` says which of the two came back ("all" or "mine").
    """
    if not frappe.db.table_exists("PM Workflow Action"):
        return {}

    user = frappe.session.user
    everyone = "System Manager" in frappe.get_roles(user)
    today = now_datetime()
    mine = {} if everyone else {"completed_by": user}

    # ── Volume and avg cycle time by DocType (completed actions, last 90 days) ─
    completed = frappe.get_all(
        "PM Workflow Action",
        filters=dict(mine, status="Completed",
                     creation=[">=", frappe.utils.add_to_date(today, days=-90)]),
        fields=["reference_doctype", "creation", "modified"],
    )

    dt_stats: dict = {}
    for row in completed:
        stats = dt_stats.setdefault(row.reference_doctype, {"count": 0, "total_days": 0})
        stats["count"] += 1
        stats["total_days"] += (row.modified - row.creation).total_seconds() / 86400

    volume = [
        {"doctype": dt, "count": v["count"], "avg_days": round(v["total_days"] / v["count"], 1)}
        for dt, v in dt_stats.items()
    ]
    volume.sort(key=lambda x: -x["count"])

    recent_completed = frappe.get_all(
        "PM Workflow Action",
        filters=dict(mine, status="Completed",
                     modified=[">=", frappe.utils.add_to_date(today, days=-30)]),
        fields=["completed_by"],
    )

    if everyone:
        pending, total_open, overdue = _site_pending(today)
        top_approvers = _top_approvers(recent_completed)
    else:
        pending, total_open, overdue = _my_desk()
        top_approvers = []

    return {
        "scope": "all" if everyone else "mine",
        "summary": {
            "total_open":          total_open,
            "completed_last_30d":  len(recent_completed),
            "overdue":             overdue,
        },
        "volume_by_doctype": volume[:15],
        "longest_pending":   pending,
        "top_approvers":     top_approvers,
    }


def _approval_steps_only(actions: list) -> list:
    """The open actions that sit at a step somebody decides at (see inbox_rules.is_approval_step).
    One that cannot be judged is kept."""
    try:
        workflows = frappe.get_all("PM Workflow", filters={"is_active": 1},
                                   fields=["name", "document_type"])
        doctype_of = {w.name: w.document_type for w in workflows}
        if not doctype_of:
            return actions
        leaving: dict = {}
        for t in frappe.get_all(
            "PM Workflow Transition",
            filters={"parent": ["in", list(doctype_of)]},
            fields=["parent", "state", "action"],
        ):
            leaving.setdefault((doctype_of.get(t.parent), t.state), []).append(t.action)
        start: dict = {}
        for name, states in _start_states(list(doctype_of), doctype_of).items():
            start.setdefault(doctype_of[name], set()).update(states)
    except Exception:
        frappe.clear_last_message()
        return actions

    def decides(a):
        actions_here = leaving.get((a.reference_doctype, a.workflow_state))
        if actions_here is None:
            return True
        return is_approval_step(actions_here, a.workflow_state in start.get(a.reference_doctype, set()))

    return [a for a in actions if decides(a)]


def _site_pending(today):
    """(oldest rows, how many are open, how many are overdue) across the site."""
    open_actions = frappe.get_all(
        "PM Workflow Action",
        filters={"status": "Open"},
        fields=["reference_doctype", "reference_name", "workflow_state", "creation"],
        order_by="creation asc",
    )
    open_actions = _approval_steps_only(open_actions)
    # counted over every open row; counting the listed ten could never report more than ten
    overdue = sum(1 for a in open_actions if (today - a.creation).days > _OVERDUE_DAYS)

    oldest = open_actions[:_LONGEST_PENDING]
    returns = _returns_among((a.reference_doctype, a.reference_name) for a in oldest)
    rows = [
        {
            "doctype":  a.reference_doctype,
            "transaction": transaction_label(
                a.reference_doctype, (a.reference_doctype, a.reference_name) in returns
            ),
            "docname":  a.reference_name,
            "state":    a.workflow_state,
            "days":     int((today - a.creation).total_seconds() / 86400),
            "doc_url":  f"/app/{_safe_slug(a.reference_doctype)}/{a.reference_name}",
        }
        for a in oldest
    ]
    return rows, len(open_actions), overdue


def _my_desk():
    """The same three figures for what is waiting on the current user, from the very list the
    Pending tab draws, so the two tabs cannot disagree. Rows forwarded to somebody else are not
    waiting on this user."""
    items = [
        i for group in get_my_pending_approvals()["groups"] for i in group["items"]
        if not i.get("is_waiting")
    ]
    # `groups` holds decisions and forwards only, so drafts never reach these figures
    items.sort(key=lambda i: -i["days"])
    keys = ("doctype", "transaction", "docname", "state", "days", "doc_url")
    rows = [{k: i.get(k) for k in keys} for i in items[:_LONGEST_PENDING]]
    return rows, len(items), sum(1 for i in items if i["days"] > _OVERDUE_DAYS)


def _top_approvers(recent_completed) -> list:
    counts: dict = {}
    for row in recent_completed:
        if row.completed_by:
            counts[row.completed_by] = counts.get(row.completed_by, 0) + 1

    out = []
    for user, count in sorted(counts.items(), key=lambda x: -x[1])[:10]:
        full_name = frappe.db.get_value("User", user, "full_name") or user.split("@")[0]
        out.append({"user": user, "name": full_name, "count": count})
    return out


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
    perm_rows = get_all_in(
        "PM Workflow Action Permitted Role",
        [a.name for a in open_actions],
        in_field="parent",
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

    # an unsent draft or a document back with its author is not an approval anybody is late with
    for action in _approval_steps_only(open_actions):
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
        from permission_manager.permission_manager.api.approver_away import hand_to_substitutes

        from permission_manager.permission_manager.api.notification_scope import users_who_may_open

        for p in perm_map.get(action.name, []):
            if p.approver_type == "Role":
                ref = frappe._dict(doctype=doctype, name=docname)
                holders = frappe.utils.user.get_users_with_role(p.approver)
                # a reminder names the document: only for holders who could open it
                holders = sorted(users_who_may_open(ref, holders))[:10]
                for u in hand_to_substitutes(holders, p.approver, ref):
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


def _role_holders(roles, doc=None) -> list:
    """Enabled users holding each role, so a stalled approval has a name to chase. With `doc`,
    only those who may open it: a role is site-wide, a document is not, and naming every holder
    listed people of other companies who could never act on it.

    Two queries for any number of roles (it was one per holder), so every step of a chain can
    carry its people."""
    roles = sorted({r for r in roles if r})
    if not roles:
        return []
    has = frappe.get_all("Has Role", filters={"role": ["in", roles], "parenttype": "User"},
                         fields=["role", "parent"])
    users = sorted({h.parent for h in has} - {"Administrator", "Guest"})
    info = {}
    for start in range(0, len(users), 500):
        for u in frappe.get_all("User", filters={"name": ["in", users[start:start + 500]], "enabled": 1},
                                fields=["name", "full_name"]):
            info[u.name] = u.full_name or u.name.split("@")[0]
    if doc is not None:
        from permission_manager.permission_manager.api.notification_scope import users_who_may_open

        able = users_who_may_open(doc, sorted(info))
        info = {user: name for user, name in info.items() if user in able}
    out = []
    for role in roles:
        people = sorted({h.parent for h in has if h.role == role and h.parent in info})
        out.append({"role": role, "users": [{"user": u, "full_name": info[u]} for u in people],
                    "count": len(people)})
    return out


def _events_from_comments(doctype: str, docname: str) -> list:
    """The trail of a document whose doctype keeps no Version rows (Track Changes off), read from
    the notes the engine writes on every move."""
    out = []
    for c in frappe.get_all(
        "Comment",
        filters={"reference_doctype": doctype, "reference_name": docname, "comment_type": "Workflow"},
        fields=["owner", "creation", "content"],
        order_by="creation asc",
    ):
        outcome, _note = read_move_comment(c.content)
        if not outcome:
            continue
        out.append({
            "by": frappe.db.get_value("User", c.owner, "full_name") or (c.owner or "").split("@")[0],
            "user": c.owner or "",
            "role": "",
            "state": "",
            "to_state": outcome,
            "action": _("Moved to {0}").format(_(outcome)),
            "on": frappe.utils.format_datetime(c.creation, "dd/MM/yy HH:mm"),
        })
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

    if not events:
        events = _events_from_comments(doctype, docname)

    cur_idx = chain_states.index(current) if current in chain_states else 0
    # A document that has reached a submitting state is finished: marking that last step
    # "current" would draw it as still waiting on somebody.
    finished = current in finals or cint(doc.get("docstatus")) == 1
    all_holders = {r["role"]: r for r in _role_holders(
        {r for st in chain_states for r in roles_at.get(st, [])}, doc=doc)}
    holders_of = {st: [all_holders[r] for r in sorted(roles_at.get(st, [])) if r in all_holders]
                  for st in chain_states}
    chain = []
    for i, st in enumerate(chain_states):
        chain.append({
            "state": st,
            "status": "done" if (i < cur_idx or finished) else "current" if i == cur_idx else "upcoming",
            "roles": sorted(roles_at.get(st, [])),
            # who holds the roles of this step, for every step and not only the one it is at:
            # the person raising it, each approver along the way
            "holders": holders_of.get(st, []),
            "by": done_by.get(st, ""),
            "final": st in finals,
        })

    return {"chain": chain,
            "roles": holders_of.get(current) or _role_holders(roles_at.get(current, set()), doc=doc),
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
                            limit: int = 200, team: int = 0) -> list:
    """Documents an approver rejected or returned, waiting on the person who raised them.

    Scoped the way History is: your own by default, everybody's for a System Manager who asks.
    "Yours" means the original submitter -- `for_submitter` on the workflow action, which survives
    an owner overwritten by a bench-execute setup -- falling back to the document's owner.

    `team=1` reads the same list for the people who report to you (the employee hierarchy),
    still only documents you may open yourself: the list query applies your permissions.
    """
    user = frappe.session.user
    all_users = cint(all_users) and "System Manager" in frappe.get_roles(user)
    team_users = None
    if cint(team) and not all_users:
        from permission_manager.permission_manager.api.approval_requests import team_users_of

        team_users = team_users_of(user)
        if not team_users:
            return []
    limit = min(cint(limit) or 200, MAX_HISTORY_ROWS)
    # Unlike History, there is no default window. A document rejected three months ago still has
    # to be corrected, and defaulting to the last 30 days hid exactly the ones most overdue: 8 of
    # the 17 outstanding on this site. A window applies only when the caller asks for one, and the
    # row count is bounded by `limit` regardless.
    window = _history_window(from_date, to_date) if not (_blank(from_date) and _blank(to_date)) else {}

    # Stock Entry approvals are decided on the Warehouse Dashboard, but a transfer sent back to the
    # person who raised it had no list anywhere, so it is listed here.
    hidden = set(_hidden_doctypes())
    state_fields = _state_fields()
    rows = []

    for doctype, states in sent_back_states().items():
        if doctype in hidden or not frappe.db.table_exists(doctype):
            continue

        meta = frappe.get_meta(doctype)
        # the workflow names the field: masters keep theirs elsewhere and never appeared here
        field = state_fields.get(doctype, "workflow_state")
        if not meta.get_field(field):
            continue

        filters = dict({field: ("in", list(states)), "docstatus": 0}, **window)
        if team_users is not None:
            # in the query, so other people's sent-back documents cannot crowd the team's out
            filters["owner"] = ("in", list(team_users))
        fields = ["name", "owner", "modified", field]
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

        mine = []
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
            if team_users is not None:
                if submitter not in team_users and doc.owner not in team_users:
                    continue
            elif not all_users and submitter != user and doc.owner != user:
                continue
            mine.append((doc, submitter))

        # the list query does not see a restriction on a line: ask for each document
        openable = _documents_user_can_open((doctype, doc.name) for doc, _s in mine)
        mine = [(doc, submitter) for doc, submitter in mine if (doctype, doc.name) in openable]
        facts = _doc_facts((doctype, doc.name) for doc, _s in mine) if mine else {}
        broken = cancelled_links_of((doctype, doc.name) for doc, _s in mine)

        for doc, submitter in mine:
            fact = facts.get((doctype, doc.name)) or frappe._dict()
            reason = _sent_back_reason(doctype, doc.name)
            is_return = (doctype, doc.name) in _returns_among([(doctype, doc.name)])
            rows.append({
                "doctype": doctype,
                "transaction": transaction_label(doctype, is_return),
                "transaction_filter": transaction_filter_value(doctype, is_return),
                "docname": doc.name,
                "state": doc.get(field),
                "party": fact.get("party") or "",
                "amount_display": _format_amount(fact.get("amount"), fact.get("currency")),
                "submitted_by": frappe.db.get_value("User", submitter, "full_name") or submitter,
                "days": max(date_diff(nowdate(), reason.get("sent_back_on") or doc.modified), 0),
                "doc_url": "/app/%s/%s" % (_safe_slug(doctype), doc.name),
                "cancelled_links": broken.get((doctype, doc.name)) or [],
                **reason,
            })

    rows.sort(key=lambda row: (-row["days"], row["docname"]))
    return rows[:limit]
