# permission_manager/permission_manager/api/approval_requests.py
"""The person who raised the document: where is it, who has it, and what can I do about it.

The approvals page answered "what is waiting on me" and "what did I already do". The initiator
-- the person who raised the purchase order and is waiting on it -- was the worst served: a
document they had just sent appeared in no tab until the first approver acted, the form banner
named a role rather than a person, a stuck document waited on nobody without anyone being told,
and there was no way to pull back a wrong submission or chase a slow approver.

* get_my_requests     -- documents I (or my team) raised that are still in flight, with who
                         holds each one: a named person, or the role and how many of its holders
                         may open the document; "nobody" when none can.
* withdraw_request    -- pull my own pending document back to its first state, with a reason,
                         audited on the document. Only while it is still waiting on an approver.
* remind_approver     -- chase whoever holds it, at most once a day per document.
* flag_stuck_approvals -- daily: open approvals nobody is able to act on, sent to the System
                         Managers in one digest.
"""

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, escape_html, flt, get_url, now_datetime

from permission_manager.permission_manager.api.approvals import (
    _doc_facts,
    _documents_user_can_open,
    _format_amount,
    _full_names,
    _hidden_doctypes,
    _only_pending_docs,
    _returns_among,
    _safe_slug,
    sent_back_states,
    transaction_filter_value,
    transaction_label,
)
from permission_manager.permission_manager.api.bulk_read import get_all_in
from permission_manager.permission_manager.api.cancelled_links import cancelled_links_of
from permission_manager.permission_manager.api.inbox_rules import (
    is_approval_step,
    is_decision_action,
    offers_withdraw,
)

#: How many holders of one role are asked "may you open this?" before the count is reported as
#: "N+": enough to say who to chase, bounded so a big role cannot slow the page.
HOLDER_CHECK_CAP = 25

#: Marks the timeline comment a reminder leaves, which is also what limits reminders to one a day.
REMINDER_MARK = "⏰ "

_NOT_A_PERSON = ("Administrator", "Guest")


# ─── Who can act on an open approval ──────────────────────────────────────────

def _request_cache(key: str) -> dict:
    """A dict that lives as long as the request (frappe.local is reset for each one)."""
    cache = getattr(frappe.local, key, None)
    if cache is None:
        cache = {}
        setattr(frappe.local, key, cache)
    return cache


def _enabled_holders(role: str) -> list:
    cache = _request_cache("pm_role_holders_cache")
    if role not in cache:
        users = frappe.get_all("Has Role", filters={"role": role, "parenttype": "User"},
                               pluck="parent")
        users = [u for u in dict.fromkeys(users) if u not in _NOT_A_PERSON]
        enabled = []
        # chunked: a role held by thousands must not build one enormous IN list
        for start in range(0, len(users), 500):
            enabled += frappe.get_all("User", filters={"name": ["in", users[start:start + 500]], "enabled": 1},
                                      pluck="name")
        cache[role] = sorted(enabled)
    return cache[role]


def _enabled(user: str) -> bool:
    if not user or user in _NOT_A_PERSON:
        return False
    cache = _request_cache("pm_user_enabled_cache")
    if user not in cache:
        cache[user] = bool(frappe.db.get_value("User", {"name": user, "enabled": 1}, "name"))
    return cache[user]


def pictures_for(actions, permitted: dict) -> dict:
    """action name -> who can act on it now, for many open PM Workflow Actions at once.

    {"people": [user...], "roles": [{"role", "users": [user...], "count", "capped"}],
     "eligible": bool}

    A pinned action is held by its named user. A role-routed action is held by the enabled
    holders of its roles who may open the document -- role permissions, User Permissions
    (company, branch ...) and the doctype's own rules, read through the list query as each holder,
    exactly as the inbox decides who sees a row. One query per holder and doctype, never one per
    document; at most HOLDER_CHECK_CAP holders of a role are asked ("N+" beyond that).
    """
    out: dict = {}
    role_docs: dict = {}
    for a in actions:
        rows = permitted.get(a.name) or []
        if a.get("assigned_to"):
            ok = _enabled(a.assigned_to)
            out[a.name] = {"people": [a.assigned_to] if ok else [], "roles": [], "eligible": ok}
            continue
        people = []
        for p in rows:
            if p.approver_type == "User" and _enabled(p.approver) and p.approver not in people:
                people.append(p.approver)
        out[a.name] = {"people": people, "roles": [], "eligible": bool(people)}
        for p in rows:
            if p.approver_type == "Role" and p.approver:
                role_docs.setdefault((p.approver, a.reference_doctype), set()).add(a.reference_name)

    openable: dict = {}
    for (role, doctype), docnames in role_docs.items():
        holders = _enabled_holders(role)
        pairs = [(doctype, n) for n in docnames]
        per_holder = {}
        for u in holders[:HOLDER_CHECK_CAP]:
            per_holder[u] = {n for _dt, n in _documents_user_can_open(pairs, user=u)}
        # Past the cap the holders are not listed, but a document none of the first ones may open
        # is still checked against the rest before anybody is told it waits on no one.
        uncovered = set(docnames) - set().union(*per_holder.values()) if per_holder else set(docnames)
        extra = {}
        for u in holders[HOLDER_CHECK_CAP:]:
            if not uncovered:
                break
            found = {n for _dt, n in _documents_user_can_open([(doctype, n) for n in uncovered], user=u)}
            for n in found:
                extra.setdefault(n, u)
            uncovered -= found
        openable[(role, doctype)] = (per_holder, len(holders) > HOLDER_CHECK_CAP, extra)

    for a in actions:
        if a.get("assigned_to"):
            continue
        for p in permitted.get(a.name) or []:
            if p.approver_type != "Role" or not p.approver:
                continue
            per_holder, capped, extra = openable[(p.approver, a.reference_doctype)]
            able = [u for u, docs in per_holder.items() if a.reference_name in docs]
            if not able and a.reference_name in extra:
                able = [extra[a.reference_name]]
            out[a.name]["roles"].append(
                {"role": p.approver, "users": able, "count": len(able), "capped": capped})
            if able:
                out[a.name]["eligible"] = True
    return out


def approver_picture(action, doc, permitted=None) -> dict:
    """Who can act on this one open action (see pictures_for)."""
    if permitted is None:
        permitted = frappe.get_all(
            "PM Workflow Action Permitted Role",
            filters={"parent": action.get("name")},
            fields=["approver_type", "approver"],
        )
    row = frappe._dict(action)
    row.reference_doctype = doc.doctype
    row.reference_name = doc.name
    return pictures_for([row], {row.name: permitted})[row.name]


def describe_picture(picture: dict, names: dict = None) -> str:
    """One line for a person to read: "Sara Ali", "PO Approver: Sara, Omar", "HO Accounts: any of 7"."""
    names = names or {}

    def name(u):
        return names.get(u) or frappe.utils.get_fullname(u) or u.split("@")[0]

    parts = [name(u) for u in picture.get("people") or []]
    for r in picture.get("roles") or []:
        if not r["count"]:
            continue
        if r["count"] <= 3 and not r["capped"]:
            parts.append("%s: %s" % (_(r["role"]), ", ".join(name(u) for u in r["users"])))
        else:
            parts.append(_("{0}: any of {1}").format(_(r["role"]), "%d%s" % (r["count"], "+" if r["capped"] else "")))
    return "; ".join(parts)


# ─── Team ─────────────────────────────────────────────────────────────────────

def team_users_of(user: str, depth: int = 3, cap: int = 500) -> set:
    """Users of the active employees who report to `user`, down to `depth` levels."""
    if not user or not frappe.db.table_exists("Employee"):
        return set()
    me = frappe.db.get_value("Employee", {"user_id": user, "status": "Active"}, "name")
    if not me:
        return set()
    seen, frontier, users = {me}, [me], set()
    for _level in range(depth):
        rows = frappe.get_all("Employee",
                              filters={"reports_to": ["in", frontier], "status": "Active"},
                              fields=["name", "user_id"])
        frontier = [r.name for r in rows if r.name not in seen]
        seen.update(frontier)
        users.update(r.user_id for r in rows if r.user_id)
        if not frontier or len(users) >= cap:
            break
    users.discard(user)
    return users


@frappe.whitelist()
def inbox_context() -> dict:
    """What the approvals page needs to decide which tabs and controls to show."""
    from permission_manager.permission_manager.api.approvals import colleague_approvals_enabled
    from permission_manager.permission_manager.api.approver_away import get_my_away

    user = frappe.session.user
    try:
        away = get_my_away()
    except Exception:
        away = {"mine": [], "covering": []}
    return {
        "has_team": bool(team_users_of(user)),
        "colleagues_enabled": colleague_approvals_enabled(),
        "away": away,
        "is_system_manager": "System Manager" in frappe.get_roles(user),
        # stock transfers are decided on the Warehouse Dashboard: the page says so
        "stock_entry_approver": _approves_stock_entries(user),
    }


def _approves_stock_entries(user: str) -> bool:
    try:
        workflows = frappe.get_all("PM Workflow", filters={"document_type": "Stock Entry", "is_active": 1},
                                   pluck="name")
        if not workflows:
            return False
        roles = set(frappe.get_roles(user))
        return any(
            is_decision_action(t.action) and t.allowed in roles
            for t in frappe.get_all("PM Workflow Transition", filters={"parent": ["in", workflows]},
                                    fields=["action", "allowed"])
        )
    except Exception:
        frappe.clear_last_message()
        return False


# ─── My Requests ──────────────────────────────────────────────────────────────

def _workflow_cache():
    return _request_cache("pm_request_wf_cache")


def _workflow_start(doctype: str, docname: str):
    """The first state of the workflow this document runs under, its doc status, and whether an
    approver decides there: (None, None, False) when it cannot be told.

    Most workflows open at a draft its author sends on ("Send for Approval"), but some open straight
    at their approval step: a Master Change Request is raised already "Pending", left only by
    Approve / Reject. Judged the way the Pending tab judges a step (inbox_rules.is_approval_step)."""
    from permission_manager.permission_manager.workflow import get_workflow_name

    cache = _workflow_cache()
    active = cache.get(("active", doctype))
    if active is None:
        active = frappe.get_all("PM Workflow", filters={"document_type": doctype, "is_active": 1},
                                pluck="name")
        cache[("active", doctype)] = active
    if len(active) == 1:
        wf_name = active[0]
    else:
        try:
            wf_name = get_workflow_name(doctype, docname)
        except Exception:
            frappe.clear_last_message()
            return None, None, False
    if not wf_name:
        return None, None, False
    if wf_name not in cache:
        wf = frappe.get_cached_doc("PM Workflow", wf_name)
        first = wf.states[0] if wf.states else None
        if not first:
            cache[wf_name] = (None, None, False)
        else:
            leaving = [t for t in (wf.transitions or []) if t.state == first.state]
            meta = {t.action: {"is_return": 1} for t in leaving if cint(t.get("is_return_for_correction"))}
            cache[wf_name] = (first.state, cint(first.doc_status),
                              is_approval_step([t.action for t in leaving], True, meta))
    return cache[wf_name]


def _initial_state(doctype: str, docname: str):
    """The first state of the workflow this document runs under, and its doc status."""
    return _workflow_start(doctype, docname)[:2]


def _with_its_author(doctype: str, docname: str, state: str) -> bool:
    """Is a document waiting at `state` a draft still with whoever raised it, rather than a request
    waiting on an approver? Only at its workflow's first state, and only when nobody decides there.

    Every document somebody raised that is still in flight is on one of their two lists: My Requests
    (waiting on an approver) or Sent Back (with them to correct). A draft never sent is on neither."""
    if not state:
        return False
    first, _status, decides = _workflow_start(doctype, docname)
    return state == first and not decides


def _has_active_workflow(doctype: str) -> bool:
    """Open actions can outlive their workflow: switching a PM Workflow off leaves the actions it
    created. Nobody can act on those through the engine, and the document is no longer in an
    approval process, so they are not "waiting on an approver"."""
    cache = _request_cache("pm_active_wf_cache")
    if doctype not in cache:
        cache[doctype] = bool(frappe.db.exists("PM Workflow", {"document_type": doctype, "is_active": 1}))
    return cache[doctype]


def _recent_reminders(pairs) -> set:
    """Which of these documents had a reminder sent in the last 24 hours."""
    since = add_to_date(now_datetime(), hours=-24)
    by_doctype: dict = {}
    for dt, dn in pairs:
        by_doctype.setdefault(dt, set()).add(dn)
    found = set()
    for dt, names in by_doctype.items():
        for c in get_all_in(
            "Comment",
            names,
            in_field="reference_name",
            filters={"reference_doctype": dt, "comment_type": "Info", "creation": [">=", since],
                     "content": ["like", REMINDER_MARK + "%"]},
            fields=["reference_name"],
        ):
            found.add((dt, c.reference_name))
    return found


@frappe.whitelist()
def get_my_requests(scope: str = "mine", light: int = 0) -> list:
    """Documents raised by me (scope="mine") or by the people who report to me (scope="team")
    that are still waiting on an approver. `light=1` returns only which documents, for a count.

    Includes stock transfers (decided on the Warehouse Dashboard, but raised by people who had no
    list of them) and documents waiting with no action row at all."""
    user = frappe.session.user
    team = scope == "team"
    users = team_users_of(user) if team else {user}
    if not users:
        return []

    rows = _waiting_requests(users, team, light)
    listed = {(r["doctype"], r["docname"]) for r in rows}
    rows += [r for r in _stranded_requests(users, team, light) if (r["doctype"], r["docname"]) not in listed]
    if not cint(light):
        _flag_transfers_on_cancelled_mr(rows)
        _flag_cancelled_links(rows)
        rows.sort(key=lambda r: (-r["waiting_days"], r["docname"]))
    return rows


def _flag_transfers_on_cancelled_mr(rows: list) -> None:
    """A stock transfer whose Material Request was cancelled is hidden from the Warehouse
    Dashboard, so no approver will ever see it. Say so on the author's row instead of "with
    Stock Manager", and offer no reminder: there is nobody to remind."""
    from permission_manager.permission_manager.api.material_request_transfers import (
        cancelled_mrs_of_transfers,
    )

    dead = cancelled_mrs_of_transfers(r["docname"] for r in rows if r["doctype"] == "Stock Entry")
    for row in rows:
        mrs = dead.get(row["docname"]) if row["doctype"] == "Stock Entry" else None
        row["mr_cancelled"] = ", ".join(mrs) if mrs else ""
        if mrs:
            row["can_remind"] = False


def _flag_cancelled_links(rows: list) -> None:
    """Name what was cancelled on the author's row: no approver can get this through, so there is
    nobody to remind."""
    broken = cancelled_links_of((r["doctype"], r["docname"]) for r in rows)
    for row in rows:
        row["cancelled_links"] = broken.get((row["doctype"], row["docname"])) or []
        if row["cancelled_links"]:
            row["can_remind"] = False


def _stranded_requests(users: set, team: bool, light: int) -> list:
    """The My Requests rows for documents these users raised that no approver has been given."""
    hidden = set(_hidden_doctypes())
    found = [d for d in stranded_documents(owners=users) if d.doctype not in hidden]
    if not found:
        return []
    pairs = [(d.doctype, d.name) for d in found]
    openable = _documents_user_can_open(pairs)
    if team:
        found = [d for d in found if (d.doctype, d.name) in openable]
    if cint(light):
        return [{"doctype": d.doctype, "docname": d.name} for d in found]

    facts = _doc_facts(openable)
    returns = _returns_among(pairs)
    names = _full_names({d.owner for d in found})
    now = now_datetime()
    rows = []
    for d in found:
        key = (d.doctype, d.name)
        fact = facts.get(key) or frappe._dict()
        is_return = key in returns
        age = int((now - d.creation).total_seconds() / 86400) if d.creation else 0
        rows.append({
            "doctype": d.doctype,
            "transaction": transaction_label(d.doctype, is_return),
            "transaction_filter": transaction_filter_value(d.doctype, is_return),
            "docname": d.name,
            "doc_url": "/app/%s/%s" % (_safe_slug(d.doctype), d.name),
            "state": d.state,
            "waiting_days": age,
            "waiting_since": frappe.utils.format_datetime(d.creation, "dd/MM/yy HH:mm"),
            "doc_days": age,
            "creation_iso": str(d.creation or "")[:10],
            "party": fact.get("party") or "",
            "amount_display": _format_amount(fact.get("amount"), fact.get("currency")),
            "company": fact.get("company") or "",
            "priority": "Medium",
            "is_forwarded": False,
            "no_eligible_approver": True,
            "can_withdraw": False,
            "can_remind": False,
            "reminded_recently": False,
            "with_text": "",
            "submitted_by": names.get(d.owner) or d.owner,
        })
    return rows


def _waiting_requests(users: set, team: bool, light: int) -> list:
    """The My Requests rows for documents holding an open action."""
    hidden = list(set(_hidden_doctypes())) or [""]
    actions = frappe.get_all(
        "PM Workflow Action",
        filters={"status": ["in", ["Open", "Forwarded"]], "reference_doctype": ["not in", hidden]},
        # ours by recorded submitter, or with none recorded (decided by the document's owner below)
        or_filters=[["for_submitter", "in", list(users)], ["for_submitter", "is", "not set"]],
        fields=["name", "reference_doctype", "reference_name", "status", "workflow_state",
                "assigned_to", "for_submitter", "creation", "priority", "is_adhoc", "adhoc_for"],
        order_by="creation asc",
        limit=5000,
    )
    # cheap pre-filter: an action whose recorded submitter is somebody else is not ours; and a
    # document sitting in a sent-back state is with its submitter, listed under Sent Back
    sent_back = sent_back_states()
    actions = [a for a in actions
               if (not a.for_submitter or a.for_submitter in users)
               and a.workflow_state not in sent_back.get(a.reference_doctype, set())
               and _has_active_workflow(a.reference_doctype)]
    actions = _only_pending_docs(actions)
    if not actions:
        return []

    facts = _doc_facts((a.reference_doctype, a.reference_name) for a in actions)

    by_doc: dict = {}
    for a in actions:
        by_doc.setdefault((a.reference_doctype, a.reference_name), []).append(a)

    mine: dict = {}
    for key, acts in by_doc.items():
        fact = facts.get(key)
        submitter = next((a.for_submitter for a in acts if a.for_submitter), None) or (fact.owner if fact else None)
        if submitter in users:
            mine[key] = (acts, submitter)
    if not mine:
        return []

    openable = _documents_user_can_open(list(mine))
    if team:
        # a manager sees only what they may open themselves
        mine = {k: v for k, v in mine.items() if k in openable}
        if not mine:
            return []
    else:
        # their own request stays listed, but says nothing about a document they may no longer open
        facts = {k: (v if k in openable else frappe._dict(creation=v.creation, docstatus=v.docstatus))
                 for k, v in facts.items()}

    # still at the start (a draft not yet sent): with its author, not waiting on an approver. A
    # workflow that opens straight at its approval step waits on an approver from the start.
    mine = {k: v for k, v in mine.items() if not _with_its_author(*k, v[0][0].workflow_state)}
    if not mine:
        return []

    if cint(light):
        # the tab badge only needs the count; who holds each one is worked out when the tab opens
        return [{"doctype": k[0], "docname": k[1]} for k in mine]

    all_actions = [a for acts, _s in mine.values() for a in acts]
    permitted: dict = {}
    names_list = [a.name for a in all_actions]
    for start in range(0, len(names_list), 500):
        for p in frappe.get_all("PM Workflow Action Permitted Role",
                                filters={"parent": ["in", names_list[start:start + 500]]},
                                fields=["parent", "approver_type", "approver"]):
            permitted.setdefault(p.parent, []).append(p)
    # who can act on each open action, in bulk (forwarded originals are held by their ad-hoc child)
    open_actions = [a for a in all_actions if a.status == "Open"]
    action_pictures = pictures_for(open_actions, permitted)

    returns = _returns_among(list(mine))
    reminded = _recent_reminders(list(mine))
    now = now_datetime()

    rows, people = [], set()
    pictures = {}
    for key, (acts, submitter) in mine.items():
        doctype, docname = key
        fact = facts.get(key) or frappe._dict()

        open_acts = [a for a in acts if a.status == "Open"]
        adhoc = next((a for a in open_acts if a.is_adhoc and a.assigned_to), None)
        picture = {"people": [], "roles": [], "eligible": False}
        for a in ([adhoc] if adhoc else open_acts):
            p = action_pictures.get(a.name) or {"people": [], "roles": [], "eligible": False}
            picture["people"] += [u for u in p["people"] if u not in picture["people"]]
            picture["roles"] += p["roles"]
            picture["eligible"] = picture["eligible"] or p["eligible"]
        pictures[key] = picture
        people.update(picture["people"])
        for r in picture["roles"]:
            people.update(r["users"])
        people.add(submitter)

        state = acts[0].workflow_state or ""
        waiting_from = min(a.creation for a in acts)
        initial, initial_status = _initial_state(doctype, docname)
        can_withdraw = offers_withdraw(
            doctype, team=team, docstatus=cint(fact.get("docstatus")), has_open_action=bool(open_acts),
            # waiting at the first state already (a workflow that opens at its approval step), there
            # is no earlier state to pull it back to: withdraw_request refuses it
            has_draft_start=initial is not None and initial_status == 0 and state != initial,
        )
        is_return = key in returns
        rows.append({
            "doctype": doctype,
            "transaction": transaction_label(doctype, is_return),
            "transaction_filter": transaction_filter_value(doctype, is_return),
            "docname": docname,
            "doc_url": "/app/%s/%s" % (_safe_slug(doctype), docname),
            "state": state,
            "submitter": submitter,
            "waiting_days": int((now - waiting_from).total_seconds() / 86400),
            "waiting_since": frappe.utils.format_datetime(waiting_from, "dd/MM/yy HH:mm"),
            "doc_days": int((now - fact.creation).total_seconds() / 86400) if fact.get("creation") else 0,
            "creation_iso": str(fact.get("creation") or waiting_from)[:10],
            "party": fact.get("party") or "",
            "amount_display": _format_amount(fact.get("amount"), fact.get("currency")),
            "company": fact.get("company") or "",
            "priority": next((a.priority for a in open_acts if a.priority), "Medium"),
            "is_forwarded": bool(adhoc),
            "no_eligible_approver": not picture["eligible"],
            "can_withdraw": can_withdraw,
            "can_remind": (not team) and bool(open_acts) and picture["eligible"],
            "reminded_recently": key in reminded,
        })

    names = _full_names(people)
    for row in rows:
        picture = pictures[(row["doctype"], row["docname"])]
        row["with_text"] = describe_picture(picture, names)
        row["submitted_by"] = names.get(row["submitter"]) or row["submitter"]
        del row["submitter"]

    return rows


# ─── Waiting with nobody to act ───────────────────────────────────────────────
# Action rows are written when a document is saved, from the workflow as it was at that moment.
# A transition added afterwards (or a template no transition covers) leaves the document at an
# approval step with no row at all: on nobody's page, and nothing ever said so.

def stranded_documents(workflow: str = None, owners=None, limit: int = 500, doctype: str = None,
                       names=None) -> list:
    """Documents sitting at a step somebody decides at, with no open PM Workflow Action.

    Each row: name, owner, creation, state, doctype, workflow. `owners` narrows to documents those
    users raised; `doctype` and `names` narrow to the documents asked about.
    """
    workflows = frappe.get_all("PM Workflow", filters={"is_active": 1},
                               fields=["name", "document_type", "workflow_state_field"])
    per_doctype: dict = {}
    for wf in workflows:
        per_doctype[wf.document_type] = per_doctype.get(wf.document_type, 0) + 1
    sent_back = sent_back_states()

    out = []
    for wf in workflows:
        if (workflow and wf.name != workflow) or (doctype and wf.document_type != doctype):
            continue
        field = wf.workflow_state_field or "workflow_state"
        states = frappe.get_all("PM Workflow Document State", filters={"parent": wf.name},
                                fields=["state", "doc_status"], order_by="idx asc")
        if not states:
            continue
        # a state an answer leaves is one somebody decides at, the first state too when the workflow
        # opens at its approval step; a draft first state is left only by sending it, so it is not
        # one. A sent-back state is with the person who raised the document.
        deciding = {
            t.state
            for t in frappe.get_all("PM Workflow Transition", filters={"parent": wf.name},
                                    fields=["state", "action", "is_return_for_correction"])
            if is_decision_action(t.action) or cint(t.is_return_for_correction)
        } - sent_back.get(wf.document_type, set())
        by_status: dict = {}
        for row in states:
            if row.state in deciding:
                by_status.setdefault(cint(row.doc_status), []).append(row.state)

        for status, at_states in by_status.items():
            filters = {field: ["in", at_states], "docstatus": status}
            if names is not None:
                filters["name"] = ["in", list(names)]
            if owners is not None:
                filters["owner"] = ["in", list(owners)]
            try:
                docs = frappe.get_all(
                    wf.document_type, filters=filters,
                    fields=["name", "owner", "creation", "%s as state" % field],
                    order_by="creation desc", limit=limit)
            except Exception:
                frappe.clear_last_message()
                continue
            if not docs:
                continue
            held = set(frappe.get_all(
                "PM Workflow Action",
                filters={"reference_doctype": wf.document_type,
                         "reference_name": ["in", [d.name for d in docs]],
                         "status": ["in", ["Open", "Forwarded"]]},
                pluck="reference_name"))
            for doc in docs:
                if doc.name in held:
                    continue
                if per_doctype[wf.document_type] > 1 and not _runs_under(wf, doc.name):
                    continue
                doc.doctype, doc.workflow = wf.document_type, wf.name
                out.append(doc)
    return out


def _runs_under(wf, docname: str) -> bool:
    from permission_manager.permission_manager.workflow import get_workflow_name

    try:
        return get_workflow_name(wf.document_type, docname) == wf.name
    except Exception:
        frappe.clear_last_message()
        return False


def heal_stranded_approvals(workflow: str = None) -> dict:
    """Open the missing action for every stranded document somebody could act on.

    Runs after a PM Workflow is saved, and can be run by hand:
    bench --site <site> execute permission_manager.permission_manager.api.approval_requests.heal_stranded_approvals
    Only action rows are written; no document is changed. Documents no transition covers are
    returned under "no_transition": they need the workflow corrected.
    """
    from permission_manager.permission_manager.doctype.pm_workflow_action import (
        pm_workflow_action as engine,
    )

    restored, nobody = [], []
    for found in stranded_documents(workflow=workflow):
        try:
            doc = frappe.get_doc(found.doctype, found.name)
            transitions = engine.get_next_possible_transitions(found.workflow, found.state, doc)
            assignments = (engine._resolve_transition_assignments(transitions, doc, found.workflow)
                           if transitions else [])
            if not assignments:
                nobody.append((found.doctype, found.name))
                continue
            engine.create_workflow_actions_for_assignments(assignments, doc)
            restored.append((found.doctype, found.name))
        except Exception:
            frappe.log_error(title="PM Workflow: could not restore an approval",
                             reference_doctype=found.doctype, reference_name=found.name)
    return {"restored": restored, "no_transition": nobody}


# ─── Withdraw ─────────────────────────────────────────────────────────────────

def _submitter_of(doc) -> str:
    from permission_manager.permission_manager.workflow import get_original_submitter

    return get_original_submitter(doc) or doc.owner


@frappe.whitelist(methods=["POST"])
def withdraw_request(doctype: str, docname: str, reason: str) -> dict:
    """Pull my own document back to the start of its workflow while it waits on an approver.

    Recorded as a workflow move on the document (a Workflow comment carrying the reason, and the
    Version the save writes), so it is audited like any approval. The open approval closes in the
    same save, as for every move. Refused once the document has been submitted or sent back, and
    for anybody but the person who raised it.
    """
    from permission_manager.permission_manager.workflow import get_workflow

    reason = (reason or "").strip()
    if not reason:
        frappe.throw(_("Say why you are withdrawing it."), title=_("Reason required"))

    doc = frappe.get_doc(doctype, docname)
    doc.check_permission("read")
    user = frappe.session.user
    if user not in (_submitter_of(doc), doc.owner):
        frappe.throw(_("Only the person who raised {0} can withdraw it.").format(docname),
                     frappe.PermissionError)
    if cint(doc.docstatus) != 0:
        frappe.throw(_("{0} has already been submitted and cannot be withdrawn.").format(docname))

    workflow = get_workflow(doctype, docname)
    state_field = workflow.workflow_state_field or "workflow_state"
    current = doc.get(state_field) or ""
    first = workflow.states[0] if workflow.states else None
    if not first or cint(first.doc_status) != 0:
        frappe.throw(_("This workflow has no draft state to return {0} to.").format(docname))
    if current == first.state:
        frappe.throw(_("{0} is already at {1}.").format(docname, frappe.bold(first.state)))
    if current in sent_back_states().get(doctype, set()):
        frappe.throw(_("{0} has been sent back to you already.").format(docname))
    if not frappe.db.exists("PM Workflow Action", {
        "reference_doctype": doctype, "reference_name": docname,
        "workflow_state": current, "status": ["in", ["Open", "Forwarded"]],
    }):
        frappe.throw(_("{0} is not waiting on an approver.").format(docname))

    doc.set(state_field, first.state)
    if first.update_field:
        doc.set(first.update_field, first.update_value)
    # the document's own hooks see this as an engine move, as they do for any action
    doc.flags.pm_workflow_action = "Withdraw"
    doc.flags.pm_workflow_comment = reason
    doc.save()

    who = frappe.utils.get_fullname(user)
    doc.add_comment(
        "Workflow",
        "<div style='padding:8px;background:#eceff1;border-left:4px solid #607d8b;border-radius:4px;'>"
        "<strong style='color:#37474f;'>↶ " + escape_html(_("Withdrawn")) + "</strong> "
        "<span style='color:#555;'>" + escape_html(_("by {0}, from {1} back to {2}").format(
            who, current, first.state)) + "</span></div>"
        "<div style='margin-top:8px;padding:8px;background:#f5f5f5;border-left:4px solid #90a4ae;"
        "border-radius:4px;'><strong>" + escape_html(_("Reason:")) + "</strong> <em>"
        + escape_html(reason) + "</em></div>",
    )
    return {"docname": docname, "state": first.state}


# ─── Remind ───────────────────────────────────────────────────────────────────

def _notify_users(users, subject: str, message_html: str, doc, from_user: str):
    """Bell + one email. Notification Log of type Alert never emails on its own."""
    users = [u for u in dict.fromkeys(users) if u and u not in _NOT_A_PERSON and u != from_user]
    for u in users:
        try:
            frappe.get_doc({
                "doctype": "Notification Log",
                "subject": subject,
                "for_user": u,
                "type": "Alert",
                "document_type": doc.doctype if doc else None,
                "document_name": doc.name if doc else None,
                "from_user": from_user,
                "email_content": message_html,
            }).insert(ignore_permissions=True)
        except Exception:
            frappe.log_error(title="PM: could not write a notification")
    emails = [e for e in {frappe.db.get_value("User", {"name": u, "enabled": 1}, "email") for u in users} if e]
    # one email each: a shared To line would hand every approver the others' addresses
    for email in sorted(emails)[:50]:
        try:
            frappe.sendmail(recipients=[email], subject=subject, message=message_html,
                            reference_doctype=doc.doctype if doc else None,
                            reference_name=doc.name if doc else None)
        except Exception:
            frappe.log_error(title="PM: could not send a notification email")
    return users


@frappe.whitelist(methods=["POST"])
def remind_approver(doctype: str, docname: str) -> dict:
    """Chase whoever holds my document. Once a day per document."""
    doc = frappe.get_doc(doctype, docname)
    doc.check_permission("read")
    user = frappe.session.user
    if user not in (_submitter_of(doc), doc.owner):
        frappe.throw(_("Only the person who raised {0} can send a reminder.").format(docname),
                     frappe.PermissionError)

    if _recent_reminders([(doctype, docname)]):
        frappe.throw(_("A reminder for {0} was already sent in the last 24 hours.").format(docname),
                     title=_("Already reminded"))

    open_actions = frappe.get_all(
        "PM Workflow Action",
        filters={"reference_doctype": doctype, "reference_name": docname, "status": "Open"},
        fields=["name", "assigned_to", "workflow_state", "creation"],
    )
    if not open_actions:
        frappe.throw(_("{0} is not waiting on an approver.").format(docname))

    from permission_manager.permission_manager.api.approver_away import hand_to_substitutes

    recipients = []
    for a in open_actions:
        picture = approver_picture(a, doc)
        recipients += picture["people"]
        for r in picture["roles"]:
            # somebody away is not the one to chase: their substitute is
            recipients += hand_to_substitutes(r["users"], r["role"], doc, exclude=(user,))
    recipients = [u for u in dict.fromkeys(recipients) if u != user]
    if not recipients:
        frappe.throw(_("Nobody is able to approve {0} at the moment. Contact your System Manager.")
                     .format(docname), title=_("No eligible approver"))

    days = int((now_datetime() - min(a.creation for a in open_actions)).total_seconds() / 86400)
    who = frappe.utils.get_fullname(user)
    link = get_url("/app/%s/%s" % (_safe_slug(doctype), docname))
    subject = _("Reminder: {0} {1} is waiting for your approval").format(_(doctype), docname)
    message = (
        "<p>" + escape_html(_("{0} is waiting on {1} {2}, which has been at {3} for {4} day(s).").format(
            who, _(doctype), docname, open_actions[0].workflow_state, days)) + "</p>"
        + '<p><a href="' + escape_html(link) + '">' + escape_html(_("Open {0}").format(docname)) + "</a> · "
        + '<a href="' + get_url("/app/pm-approval-inbox") + '">' + escape_html(_("My Approvals")) + "</a></p>"
    )
    sent = _notify_users(recipients, subject, message, doc, user)

    frappe.get_doc({
        "doctype": "Comment",
        "comment_type": "Info",
        "reference_doctype": doctype,
        "reference_name": docname,
        "content": REMINDER_MARK + _("Reminder sent to the approver by {0} ({1} people).").format(who, len(sent)),
    }).insert(ignore_permissions=True)
    return {"reminded": len(sent)}


# ─── Stuck approvals ──────────────────────────────────────────────────────────

def flag_stuck_approvals():
    """Daily: open approvals that nobody is able to act on, told to the System Managers.

    A role-routed approval is held only by role holders who may open the document; when every
    holder is kept off it by User Permissions (or nobody holds the role, or the named approver
    was disabled), the document waits on no one and nobody was told.
    """
    if not frappe.db.table_exists("PM Workflow Action"):
        return
    actions = frappe.get_all(
        "PM Workflow Action",
        filters={"status": "Open"},
        fields=["name", "reference_doctype", "reference_name", "workflow_state", "assigned_to",
                "creation"],
    )
    # a document in a sent-back state, or still at its first state (a draft not yet sent), is
    # with the person who raised it, not stuck
    sent_back = sent_back_states()
    actions = [a for a in _only_pending_docs(actions)
               if _has_active_workflow(a.reference_doctype)
               and a.workflow_state not in sent_back.get(a.reference_doctype, set())
               and not _with_its_author(a.reference_doctype, a.reference_name, a.workflow_state)]
    permitted: dict = {}
    names_list = [a.name for a in actions]
    for start in range(0, len(names_list), 500):
        for p in frappe.get_all("PM Workflow Action Permitted Role",
                                filters={"parent": ["in", names_list[start:start + 500]]},
                                fields=["parent", "approver_type", "approver"]):
            permitted.setdefault(p.parent, []).append(p)
    pictures = pictures_for(actions, permitted)
    stuck = [a for a in actions if not pictures[a.name]["eligible"]]
    stuck += [
        frappe._dict(reference_doctype=d.doctype, reference_name=d.name, workflow_state=d.state)
        for d in stranded_documents()
    ]
    if not stuck:
        return

    managers = [u for u in frappe.get_all("Has Role", filters={"role": "System Manager", "parenttype": "User"},
                                          pluck="parent") if u not in _NOT_A_PERSON]
    managers = frappe.get_all("User", filters={"name": ["in", managers], "enabled": 1}, pluck="name") if managers else []
    if not managers:
        return

    lines = "".join(
        "<li>" + escape_html("%s %s" % (_(a.reference_doctype), a.reference_name)) + " · "
        + escape_html(a.workflow_state or "") + " · "
        + '<a href="' + escape_html(get_url("/app/%s/%s" % (_safe_slug(a.reference_doctype), a.reference_name)))
        + '">' + escape_html(_("open")) + "</a></li>"
        for a in stuck[:200]
    )
    subject = _("{0} approval(s) have nobody able to act on them").format(len(stuck))
    message = (
        "<p>" + escape_html(_("These documents are waiting on nobody: no user holding the approving role may "
                              "open them, or the workflow has no step for them. Grant access, reassign "
                              "the approver from the document (Workflow > Reassign Approver), or correct "
                              "the workflow.")) + "</p><ul>" + lines + "</ul>"
    )
    _notify_users(managers, subject, message, None, "Administrator")


# ─── Coming to you ────────────────────────────────────────────────────────────

#: How many documents one call reads to work out their route. Each is loaded once to evaluate
#: its transition conditions; past this many the oldest-waiting are kept.
UPCOMING_DOC_CAP = 250


@frappe.whitelist()
def get_upcoming_approvals() -> list:
    """Documents still at an earlier step whose route will reach a step this user acts on.

    The engine opens an action only for a document's current state, so an approver of a later
    step saw nothing until the document arrived. This reads ahead, read-only: for each open
    document the user may open, the route from where it is now is followed through the
    transitions its own conditions allow (rejections, returns and the way back to the first
    state are not a route forward), and the document is listed when that route reaches a state
    whose transitions the user's roles may perform. Nothing here can be approved early; the row
    says where it is now and where it will reach the user.
    """
    from permission_manager.permission_manager.api.approvals import _condition_holds

    user = frappe.session.user
    if user in ("Administrator", "Guest"):
        return []
    roles = set(frappe.get_roles(user))

    workflows = frappe.get_all("PM Workflow", filters={"is_active": 1},
                               fields=["name", "document_type", "workflow_state_field"])
    if not workflows:
        return []
    by_wf = {w.name: w for w in workflows}
    transitions = frappe.get_all(
        "PM Workflow Transition",
        filters={"parent": ["in", list(by_wf)]},
        fields=["parent", "idx", "state", "action", "next_state", "allowed", "approver_type",
                "condition", "is_return_for_correction"],
        order_by="idx asc",
    )
    sent_back = sent_back_states()
    first_state, optional = {}, {}
    for row in frappe.get_all("PM Workflow Document State", filters={"parent": ["in", list(by_wf)]},
                              fields=["parent", "state", "idx", "is_optional_state"], order_by="idx asc"):
        first_state.setdefault(row.parent, row.state)
        optional[(row.parent, row.state)] = cint(row.is_optional_state)

    mine: dict = {}       # workflow -> states where this user may act
    forward: dict = {}    # workflow -> transitions that move a document on
    for t in transitions:
        # a step of mine is one where the engine would put an approval in my inbox: a transition I
        # may perform into a state that is not optional (actions are created for exactly those)
        if ((t.approver_type == "Role" and t.allowed in roles) or (t.approver_type == "User" and t.allowed == user)) \
                and t.next_state and not optional.get((t.parent, t.next_state)):
            mine.setdefault(t.parent, set()).add(t.state)
        wf_doctype = by_wf[t.parent].document_type
        backwards = (
            (t.action or "").strip().lower().startswith("reject")
            or cint(t.is_return_for_correction)
            or t.next_state == first_state.get(t.parent)
            or t.next_state in sent_back.get(wf_doctype, set())
        )
        if not backwards and t.next_state:
            forward.setdefault(t.parent, []).append(t)
    # a step the user acts on that is the first state is raising documents, not approving them
    for wf_name in list(mine):
        mine[wf_name].discard(first_state.get(wf_name))
        if not mine[wf_name]:
            del mine[wf_name]
    if not mine:
        return []

    wf_of_doctype: dict = {}
    for w in workflows:
        wf_of_doctype.setdefault(w.document_type, []).append(w.name)
    doctypes = [dt for dt, names in wf_of_doctype.items() if any(n in mine for n in names)]
    hidden = set(_hidden_doctypes()) | {"Stock Entry"}
    doctypes = [dt for dt in doctypes if dt not in hidden]
    if not doctypes:
        return []

    actions = frappe.get_all(
        "PM Workflow Action",
        filters={"status": ["in", ["Open", "Forwarded"]], "reference_doctype": ["in", doctypes]},
        fields=["name", "reference_doctype", "reference_name", "workflow_state", "creation", "priority",
                "for_submitter"],
        order_by="creation asc",
    )
    actions = _only_pending_docs(actions)
    first_per_doc: dict = {}
    for a in actions:
        first_per_doc.setdefault((a.reference_doctype, a.reference_name), a)
    # a document already at a step of mine is in Pending, not coming; one still at its first
    # state is an unsent draft, with its author until it is sent
    candidates = {k: a for k, a in first_per_doc.items()
                  if not any(a.workflow_state in mine.get(n, set()) for n in wf_of_doctype.get(k[0], []))
                  and not any(a.workflow_state == first_state.get(n) for n in wf_of_doctype.get(k[0], []))
                  # sent back: with its author, not on its way to anybody
                  and a.workflow_state not in sent_back.get(k[0], set())}
    if not candidates:
        return []
    openable = _documents_user_can_open(list(candidates))
    keys = [k for k in candidates if k in openable][:UPCOMING_DOC_CAP]
    if not keys:
        return []

    from permission_manager.permission_manager.workflow import get_workflow_name

    rows, people = [], set()
    facts = _doc_facts(keys)
    returns = _returns_among(keys)
    now = now_datetime()
    for key in keys:
        a = candidates[key]
        names = wf_of_doctype.get(key[0], [])
        if len(names) == 1:
            wf_name = names[0]
        else:
            try:
                wf_name = get_workflow_name(key[0], key[1])
            except Exception:
                frappe.clear_last_message()
                continue
        if wf_name not in mine:
            continue
        try:
            doc = frappe.get_doc(key[0], key[1])
        except Exception:
            frappe.clear_last_message()
            continue

        # fewest steps forward from where it is to a state of mine, through what its conditions allow
        edges: dict = {}
        for t in forward.get(wf_name, []):
            if _condition_holds(t.condition, doc):
                edges.setdefault(t.state, []).append(t.next_state)
        start, targets = a.workflow_state, mine[wf_name]
        seen, queue, path = {start}, [[start]], None
        while queue and path is None:
            p = queue.pop(0)
            for nxt in edges.get(p[-1], []):
                if nxt in seen:
                    continue
                if nxt in targets:
                    path = p + [nxt]
                    break
                seen.add(nxt)
                queue.append(p + [nxt])
        if not path:
            continue

        fact = facts.get(key) or frappe._dict()
        submitter = a.for_submitter or fact.get("owner") or ""
        people.add(submitter)
        is_return = key in returns
        rows.append({
            "name": "upcoming::%s::%s" % key,
            "doctype": key[0],
            "docname": key[1],
            "transaction": transaction_label(key[0], is_return),
            "transaction_filter": transaction_filter_value(key[0], is_return),
            "doc_url": "/app/%s/%s" % (_safe_slug(key[0]), key[1]),
            "state": a.workflow_state,
            "reaches_at": path[-1],
            "steps_away": len(path) - 1,
            "waiting_days": int((now - a.creation).total_seconds() / 86400),
            "doc_days": int((now - fact.creation).total_seconds() / 86400) if fact.get("creation") else 0,
            "creation_iso": str(fact.get("creation") or a.creation)[:10],
            "party": fact.get("party") or "",
            "amount": flt(fact.get("amount")),
            "amount_display": _format_amount(fact.get("amount"), fact.get("currency")),
            "company": fact.get("company") or "",
            "priority": a.priority or "Medium",
            "creator_user": submitter,
            "upcoming": True,
        })

    names = _full_names(people)
    for row in rows:
        row["creator"] = names.get(row.pop("creator_user")) or ""
    rows.sort(key=lambda r: (r["steps_away"], -r["waiting_days"]))
    return rows
