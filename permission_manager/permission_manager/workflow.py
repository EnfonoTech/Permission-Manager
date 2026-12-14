"""
Permission Manager — PM Workflow Engine
Author: siva <siva@enfono.com>

Enhanced Frappe workflow system with:
  - Company / dimension-level workflow scoping
  - Employee Approver Matrix: per-submitter, per-level, per-scope routing
  - Active Delegation: OOO / leave cover for approvers
  - Admin Reassignment: manually redirect a pending approval
  - Bulk approval, comment support, email alerts
"""

import json
from collections import defaultdict
from typing import Union

import frappe
from frappe import _
from frappe.model.docstatus import DocStatus
from frappe.model.document import Document
from frappe.utils import cint, escape_html, today

from permission_manager.permission_manager.api.inbox_rules import requires_comment


# ─── Doctype allow-list cache ─────────────────────────────────────────────────
# Keeps a Redis-cached set of doctypes that have at least one active PM Workflow.
# process_workflow_actions checks this first — if the doctype isn't in the set
# the function returns immediately with zero additional DB queries.

_CACHE_KEY = "pm_workflow_active_doctypes"
_CACHE_TTL = 600  # 10 minutes; hard-invalidated on PM Workflow save/trash


def _get_active_workflow_doctypes() -> set:
    if not frappe.db.table_exists("PM Workflow"):
        return set()
    cached = frappe.cache().get_value(_CACHE_KEY)
    if cached is not None:
        return set(cached)
    doctypes = frappe.get_all("PM Workflow", filters={"is_active": 1}, pluck="document_type")
    frappe.cache().set_value(_CACHE_KEY, list(set(doctypes)), expires_in_sec=_CACHE_TTL)
    return set(doctypes)


def clear_workflow_doctype_cache():
    frappe.cache().delete_value(_CACHE_KEY)


# ─── Applicability, decided by whoever owns the policy ────────────────────────
# A PM Workflow is defined per doctype, but a doctype is not always routed as a whole: one client
# routes Sales Invoice *returns above a threshold* and nothing else. That rule is theirs, not this
# app's -- this app is installed on every PM site -- so it is asked for rather than known.
#
# An app answers by naming a function in its hooks.py:
#
#     pm_workflow_applicability = ["their_app.their_module.their_resolver"]
#
# resolver(doctype, doc) -> None | dict, where None means "no opinion" and the dict may carry:
#     applies          whether a workflow governs THIS document (doc is not None)
#     conditional      this doctype is routed only in part -- keep it off the boot-time list
#     guard_submit     treat it as submit-guarded even if it is not in SUBMIT_GUARD_DOCTYPES
#     require_workflow refuse the submit when no workflow covers it, rather than letting it pass
#     message          what to say when refusing for a missing workflow
APPLICABILITY_HOOK = "pm_workflow_applicability"


def applicability_verdicts(doctype: str, doc=None) -> list:
    """Every registered opinion about this doctype / document.

    A resolver that raises is skipped, not fatal: a broken answer must never unroute an approval
    chain, which is worse than routing one document too many.
    """
    verdicts = []
    for method in frappe.get_hooks(APPLICABILITY_HOOK) or []:
        try:
            verdict = frappe.get_attr(method)(doctype, doc)
        except Exception:
            frappe.log_error(title=f"Permission Manager: {method} failed")
            continue
        if verdict:
            verdicts.append(verdict)
    return verdicts


def workflow_applies(doctype: str, doc=None) -> bool:
    """Whether a PM Workflow on this doctype governs this document.

    Routed unless a resolver says otherwise, so a site with no resolver behaves exactly as before.
    """
    for verdict in applicability_verdicts(doctype, doc):
        if "applies" in verdict and not verdict["applies"]:
            return False
    return True


# ─── State / field helpers ────────────────────────────────────────────────────

def get_doc_workflow_state(doc):
    workflow_name = get_workflow_name(doc.get("doctype"), doc.get("name"))
    workflow_state_field = get_workflow_state_field(workflow_name)
    return doc.get(workflow_state_field)


def get_workflow_state_field(workflow_name):
    return get_workflow_field_value(workflow_name, "workflow_state_field")


def send_email_alert(workflow_name):
    return get_workflow_field_value(workflow_name, "send_email_alert")


def get_workflow_field_value(workflow_name, field):
    return frappe.get_cached_value("PM Workflow", workflow_name, field)


# ─── Company hierarchy ────────────────────────────────────────────────────────

def get_closest_company_with_workflow(company: str, workflows: list[dict]) -> str | None:
    if any(wf.company == company for wf in workflows):
        return company
    current = company
    while True:
        parent = frappe.db.get_value("Company", current, "parent_company")
        if not parent:
            break
        if any(wf.company == parent and wf.allow_descendants for wf in workflows):
            return parent
        current = parent
    return None


# ─── Workflow resolution ──────────────────────────────────────────────────────

@frappe.whitelist()
def get_workflow_name(doctype: str, docname: str | int = None, doc=None) -> str | None:
    """Resolve the most specific active PM Workflow for a document.

    Resolution order (most specific wins):
      1. Company-specific workflows, ranked by dimension specificity
      2. Global (no-company) workflows, ranked by dimension specificity

    Pass `doc` when the caller already holds the document. A document submitted
    programmatically runs its before_submit hooks *before* its row is inserted, yet it already
    carries the name autoname handed it - so reading that name back would look up a row that
    does not exist yet and throw, taking the whole parent transaction with it.
    """
    if not frappe.db.table_exists("PM Workflow"):
        return None

    if isinstance(doc, str):
        # Whitelisted, so a caller over HTTP can only ever send a string here. Ignore it and
        # fall back to the name.
        doc = None
    if doc is None and docname and frappe.db.exists(doctype, docname):
        doc = frappe.get_doc(doctype, docname)
    company = getattr(doc, "company", None) or frappe.defaults.get_user_default("Company")
    project = getattr(doc, "project", None)
    cost_center = getattr(doc, "cost_center", None)
    user = getattr(doc, "owner", None) or frappe.session.user

    # A workflow is defined per doctype, but a doctype is not always routed as a whole -- a
    # client may route Sales Invoice returns above a threshold and nothing else. Whoever owns
    # that policy answers through the pm_workflow_applicability hook; answering None here
    # settles the entire surface at once -- the form restores its native Submit and the submit
    # guard has no state to refuse.
    if not workflow_applies(doctype, doc):
        return None

    workflows = frappe.get_all(
        "PM Workflow",
        filters={"document_type": doctype, "is_active": 1},
        fields=["name", "company", "project", "cost_center", "allow_descendants", "user"],
    )
    if not workflows:
        return None

    accounting_dimensions = frappe.get_all(
        "Accounting Dimension", filters={"disabled": 0}, pluck="fieldname"
    )

    def _pick(candidates):
        for check in [
            lambda wf: wf.user and wf.user == user,
            lambda wf: any(
                getattr(wf, d, None) and getattr(doc, d, None) == getattr(wf, d, None)
                for d in accounting_dimensions
            ) if accounting_dimensions and doc else False,
            lambda wf: wf.cost_center and wf.cost_center == cost_center,
            lambda wf: wf.project and wf.project == project,
            lambda wf: True,
        ]:
            for wf in candidates:
                if check(wf):
                    return wf.name
        return None

    # 1. Company-specific match (respects parent-company inheritance)
    if company:
        closest_company = get_closest_company_with_workflow(company, workflows)
        if closest_company:
            company_workflows = [wf for wf in workflows if wf.company == closest_company]
            result = _pick(company_workflows)
            if result:
                return result

    # 2. Global fallback — workflows with no company set
    global_workflows = [wf for wf in workflows if not wf.company]
    return _pick(global_workflows)


@frappe.whitelist()
def get_workflow(doctype: str, docname: str | int = None, doc=None, throw: bool = True):
    """The PM Workflow governing this document, or nothing if none does.

    `throw=False` is for callers that are only asking whether a workflow applies - a guard that
    runs on every submit cannot raise merely because this site does not route that doctype.
    """
    workflow_name = get_workflow_name(doctype, docname, doc=doc)
    if not workflow_name:
        if not throw:
            return None
        frappe.throw(
            _(f"No active PM Workflow found for {doctype}."),
            title=_("Workflow Missing"),
        )
    return frappe.get_cached_doc("PM Workflow", workflow_name)


# ═══════════════════════════════════════════════════════════════════════════════
# EMPLOYEE APPROVER MATRIX — Resolution Engine
# ═══════════════════════════════════════════════════════════════════════════════

def get_original_submitter(doc) -> str:
    """
    Return the user whose Employee Approval Chain should be used for matrix resolution.

    Priority:
      1. for_submitter on the most recent PM Workflow Action for this document
         (carries the original submitter across multi-level approvals even after
          the doc.owner gets overwritten by frappe.session.user during bench-execute setup)
      2. doc.owner as fallback
    """
    if not frappe.db.table_exists("PM Workflow Action"):
        return doc.get("owner") or ""
    submitter = frappe.db.get_value(
        "PM Workflow Action",
        {
            "reference_doctype": doc.get("doctype"),
            "reference_name": doc.get("name"),
        },
        "for_submitter",
        order_by="creation desc",
    )
    return submitter or doc.get("owner") or ""


def resolve_approver(submitter_user: str, level: int, doctype: str = None, workflow_name: str = None) -> str | None:
    """
    Resolve the effective approver for a submitter at a given level.

    Lookup priority (most specific wins):
      1. DocType-specific chain entry  (applies_to = 'Specific DocType', document_type_name = doctype)
      2. Module-specific chain entry   (applies_to = 'Specific Module', module matches doctype's module)
      3. Global chain entry            (applies_to = 'All DocTypes')
      4. None → caller uses role-based fallback

    After finding the mapped approver, checks for an active Delegation
    (PM Approver Delegation) and returns the substitute if one exists.
    """
    if not frappe.db.table_exists("PM Employee Approval Chain"):
        return None

    # Find the Employee record for the submitter
    employee = frappe.db.get_value("Employee", {"user_id": submitter_user, "status": "Active"}, "name")
    if not employee:
        return None

    # Get the approval chain child table
    chain = frappe.get_all(
        "PM Employee Approval Chain",
        filters={"parent": employee, "parenttype": "Employee", "level": level},
        fields=["approver", "applies_to", "module", "document_type_name"],
        order_by="idx asc",
    )

    if not chain:
        return None

    # Determine the doctype's module for module-scope matching
    dt_module = None
    if doctype:
        dt_module = frappe.db.get_value("DocType", doctype, "module")

    # Score each chain row by specificity: 3=DocType, 2=Module, 1=All
    best_approver = None
    best_score = 0

    for row in chain:
        scope = row.applies_to

        if scope == "Specific DocType":
            if row.document_type_name == doctype:
                score = 3
            else:
                continue
        elif scope == "Specific Module":
            if dt_module and row.module == dt_module:
                score = 2
            else:
                continue
        else:  # "All DocTypes"
            score = 1

        if score > best_score:
            best_score = score
            best_approver = row.approver

    if not best_approver:
        return None

    # Check for active delegation
    return _apply_delegation(best_approver, doctype)


def _apply_delegation(approver: str, doctype: str = None) -> str:
    """
    Return the effective approver, substituting a delegate if one is active today.
    Checks scope: All DocTypes → Module → Specific DocType.
    """
    if not frappe.db.table_exists("PM Approver Delegation"):
        return approver

    today_str = today()
    candidates = frappe.get_all(
        "PM Approver Delegation",
        filters={
            "original_approver": approver,
            "is_active": 1,
            "from_date": ["<=", today_str],
            "to_date": [">=", today_str],
        },
        fields=["substitute_approver", "scope", "module", "document_type_name"],
        order_by="creation desc",
    )

    if not candidates:
        return approver

    dt_module = frappe.db.get_value("DocType", doctype, "module") if doctype else None

    # Pick most specific delegation
    for scope_level in ["Specific DocType", "Specific Module", "All DocTypes"]:
        for d in candidates:
            if d.scope != scope_level:
                continue
            if scope_level == "Specific DocType" and d.document_type_name == doctype:
                return d.substitute_approver
            elif scope_level == "Specific Module" and dt_module and d.module == dt_module:
                return d.substitute_approver
            elif scope_level == "All DocTypes":
                return d.substitute_approver

    return approver


# ─── Transition resolution ────────────────────────────────────────────────────

@frappe.whitelist()
def get_transitions(
    doc: Union[Document, str, dict],
    workflow: str = None,
    current_state: str = None,
    raise_exception: bool = False,
) -> list[dict]:
    """Return the transitions available to the current user for this document."""
    if not isinstance(doc, Document):
        doc = frappe.get_doc(frappe.parse_json(doc))
        if not doc.get("name"):
            return []
        doc.load_from_db()

    if doc.is_new():
        return []

    doc.check_permission("read")

    workflow_doc = (
        frappe.get_doc("PM Workflow", workflow)
        if workflow
        else get_workflow(doc.doctype, doc.name)
    )
    current_state = current_state or doc.get(workflow_doc.workflow_state_field)
    if not current_state:
        current_state = workflow_doc.transitions[0].state

    state = next((s for s in workflow_doc.states if s.state == current_state), None)
    if state and cint(state.doc_status) != cint(doc.get("docstatus")):
        frappe.throw(
            _("Workflow state '{0}' is incompatible with document status ({1}).").format(
                state.state, doc.get("docstatus")
            ),
            title=_("Invalid Workflow State"),
        )
        return []

    if not current_state:
        if raise_exception:
            frappe.throw(_("Workflow State not set"))
        return []

    # Pass full doc so matrix lookups can use doctype + owner
    transitions = get_allowed_transitions_for_user(
        workflow_doc.name, current_state, frappe.session.user, doc
    )
    # the form asks for a reason by the same rule apply_workflow refuses by
    for t in transitions:
        t["requires_comment"] = requires_comment(t.get("action"), t)
    # Administrator is unrestricted: don't gate on transition conditions
    # (e.g. the warehouse-User-Permission checks on Stock Entry accept/reject),
    # so admin can see and act on every pending document.
    if frappe.session.user == "Administrator":
        return transitions
    return [t for t in transitions if is_transition_condition_satisfied(t, doc)]


def _holds_reassigned_action(doc, current_state: str, user: str) -> bool:
    """True if an administrator handed this document's open approval to `user` by name.

    reassign_workflow_approver stamps `is_reassigned` on the action it moves, and that stamp, not
    the assignment alone, is what carries authority. A matrix-routed action is pinned to a named
    user too, but the Employee Approval Chain decides who may act on it and has to keep deciding;
    treating every pinned action as authority would let an approver the chain has since moved on
    from keep the right to approve a document that is no longer theirs.
    """
    if doc is None or not doc.get("name") or not current_state or not user:
        return False
    # New code can reach a site a moment before the migrate that adds the column, and nothing can
    # have been stamped until then.
    if not frappe.db.has_column("PM Workflow Action", "is_reassigned"):
        return False
    return bool(
        frappe.db.exists(
            "PM Workflow Action",
            {
                "reference_doctype": doc.get("doctype"),
                "reference_name": doc.get("name"),
                "workflow_state": current_state,
                "assigned_to": user,
                "status": "Open",
                "is_reassigned": 1,
                "is_adhoc": 0,
            },
        )
    )


def get_allowed_transitions_for_user(
    workflow: str,
    current_state: str,
    user: str = None,
    doc=None,
) -> list[dict]:
    """
    Return transitions the given user may perform from current_state.

    When a transition has use_approver_matrix=1:
      - Resolve the approver from the submitter's Employee Approval Chain
      - Only allow if current user IS that resolved approver
    Otherwise use standard role / user check.

    Two kinds of direct assignment override the above for the one document and step they name:
    an ad-hoc (forwarded) approver, and an approver an administrator reassigned the approval to.
    """
    user = user or frappe.session.user
    transitions = frappe.get_all(
        "PM Workflow Transition",
        filters={"parent": workflow, "state": current_state},
        fields=["*"],
        order_by="idx asc",
    )
    user_roles = frappe.get_roles(user)

    # Administrator is unrestricted — may perform any transition from the state.
    if user == "Administrator":
        return transitions

    # Ad-hoc (forwarded) approver: authority comes from the direct assignment,
    # not from a role. If this user holds an Open ad-hoc action for this doc at
    # the current state, let them perform any transition from the state
    # (role/matrix bypassed); doc-based conditions are still enforced by the
    # caller via is_transition_condition_satisfied.
    if doc is not None and doc.get("name"):
        adhoc = frappe.db.get_value(
            "PM Workflow Action",
            {
                "reference_doctype": doc.get("doctype"),
                "reference_name": doc.get("name"),
                "workflow_state": current_state,
                "assigned_to": user,
                "is_adhoc": 1,
                "status": "Open",
            },
            ["name", "return_to_originator"],
            as_dict=True,
        )
        if adhoc:
            # Forwarded with "Return to me after their input": this user may give input but
            # may not move the document — apply_workflow sends it back to the forwarder
            # instead. Offering transitions here would only render buttons the engine
            # refuses to honour. Enforcement lives in apply_workflow, not here.
            if cint(adhoc.return_to_originator):
                return []
            return transitions

    # Reassigned approver: an administrator named this user as the approver of this very approval
    # (reassign_workflow_approver), usually because nobody who holds the step's role can take it.
    # The authority comes from that decision, not from a role, which is the point of doing it.
    # Whatever the caller enforces afterwards still applies: the transition's own condition and
    # the self-approval rule.
    if _holds_reassigned_action(doc, current_state, user):
        return transitions

    allowed = []

    doc_owner = get_original_submitter(doc) if doc else None
    doc_type = doc.get("doctype") if doc else None

    # Covering for an absent approver (PM Approver Delegation, see api/approver_away.py): a role
    # the absent person holds counts as this user's for a document the absent person could open
    # themselves. Never for Administrator / Guest, and only while the delegation runs.
    covered: dict = {}
    if doc is not None and doc.get("name"):
        try:
            from .api.approver_away import delegated_roles

            covered = delegated_roles(user, doc_type)
        except Exception:
            covered = {}

    def _holds(role):
        if not role:
            return False
        if role in user_roles:
            return True
        if role in covered:
            from .api.approver_away import covering_for_doc

            ref = doc if isinstance(doc, Document) else frappe.get_doc(doc_type, doc.get("name"))
            return bool(covering_for_doc(user, role, ref))
        return False

    for t in transitions:
        if t.get("use_approver_matrix"):
            if not doc_owner:
                continue

            resolved = resolve_approver(
                submitter_user=doc_owner,
                level=t.get("matrix_level") or 1,
                doctype=doc_type,
                workflow_name=workflow,
            )

            if resolved:
                # Only the resolved approver (or their active delegate) can act
                if resolved == user:
                    allowed.append(t)
            else:
                # No matrix entry → fall back to the configured role
                if _holds(t.get("matrix_fallback_role")):
                    allowed.append(t)

        elif t.approver_type == "Role" and _holds(t.allowed):
            allowed.append(t)
        elif t.approver_type == "User" and t.allowed == user:
            allowed.append(t)

    return allowed


def get_all_transitions_from_state(workflow_name: str, current_state: str, doc=None) -> list[dict]:
    """
    Return ALL transitions from the current state regardless of user.
    Used by process_workflow_actions to determine who should receive action items.
    """
    transitions = frappe.get_all(
        "PM Workflow Transition",
        filters={"parent": workflow_name, "state": current_state},
        fields=["*"],
        order_by="idx asc",
    )
    return [t for t in transitions if _is_condition_satisfied_for_routing(t, doc)]


def _is_condition_satisfied_for_routing(transition, doc) -> bool:
    """
    Evaluate a transition condition for action-creation routing purposes.

    Session-dependent conditions (those referencing frappe.session) are skipped
    here — at action-creation time the session user is the submitter, not the
    approver, so evaluating them would incorrectly drop valid transitions and
    prevent actions from appearing in the approval inbox.

    These conditions are still fully enforced at execution time via
    get_transitions → is_transition_condition_satisfied, where session.user IS
    the approver attempting the action.
    """
    if not transition.condition:
        return True
    if "frappe.session" in transition.condition:
        return True
    try:
        return bool(frappe.safe_eval(
            transition.condition, get_workflow_safe_globals(), dict(doc=doc.as_dict())
        ))
    except Exception:
        return True


def has_approval_access(user, doc, transition) -> bool:
    return (
        user == "Administrator"
        or transition.get("allow_self_approval")
        or user != doc.get("owner")
    )


def get_open_return_adhoc_action(doc, current_state: str, user: str):
    """The Open ad-hoc action this user holds that was forwarded "return to me", if any.

    Such an approver is a reviewer, not a decision maker: whatever they choose, the document
    goes back to the person who forwarded it for the final call.
    """
    if doc is None or not doc.get("name") or not current_state:
        return None

    return frappe.db.get_value(
        "PM Workflow Action",
        {
            "reference_doctype": doc.get("doctype"),
            "reference_name": doc.get("name"),
            "workflow_state": current_state,
            "assigned_to": user,
            "is_adhoc": 1,
            "status": "Open",
            "return_to_originator": 1,
        },
        "name",
    )


# ─── Workflow application ─────────────────────────────────────────────────────

@frappe.whitelist()
def apply_workflow(doc, action: str, comment: str = None, priority: str = None,
                   enforce_reason: int = 0):
    """Move a document by one workflow action.

    `enforce_reason` (sent by the document form) refuses a reject or return with no comment.
    Routes with nowhere to type one, such as a bulk run or an e-mailed link, do not send it.
    """
    doc = frappe.get_doc(frappe.parse_json(doc))
    doc.load_from_db()
    if priority:
        frappe.local._pm_action_priority = priority

    workflow = get_workflow(doc.doctype, doc.name)
    user = frappe.session.user

    # ── "Return to me after their input" ───────────────────────────────────────────────
    # The forwarder ticked that box, so this reviewer's response must come back to them
    # instead of moving the document on. This is checked before get_transitions() because
    # that function deliberately returns no transitions for such a user, and it is checked
    # here — the single choke point every entry route funnels through (inbox, document form,
    # emailed link, bulk action, warehouse dashboard) — so no route can bypass it, not even
    # Administrator, whose role checks are otherwise short-circuited.
    current_state = doc.get(workflow.workflow_state_field)
    adhoc_return = get_open_return_adhoc_action(doc, current_state, user)
    if adhoc_return:
        # the label still has to be a real transition of this state, just not one this
        # reviewer is allowed to complete
        if not frappe.db.exists(
            "PM Workflow Transition",
            {"parent": workflow.name, "state": current_state, "action": action},
        ):
            frappe.throw(_("Invalid Workflow Action: %s") % action)

        from permission_manager.permission_manager.doctype.pm_workflow_action.pm_workflow_action import (
            return_adhoc_to_originator,
        )

        return_adhoc_to_originator(adhoc_return, comment, responded_action=action)
        frappe.msgprint(
            _("Your input on %s went back to the approver who forwarded it — the workflow did "
              "not advance.") % frappe.bold(action),
            alert=True,
            indicator="blue",
        )
        return doc

    transitions = get_transitions(doc, workflow.name)

    transition = next((t for t in transitions if t.action == action), None)
    if not transition:
        frappe.throw(_("Invalid Workflow Action: {0}").format(action))

    if not has_approval_access(user, doc, transition):
        frappe.throw(_("Self-approval is not allowed for this action."))

    if cint(enforce_reason) and not (comment or "").strip() and requires_comment(action, transition):
        frappe.throw(_("Give a reason for {0}: it is sent to the person who raised {1}.").format(
            frappe.bold(_(action)), doc.name), title=_("Reason required"))

    is_return = bool(transition.get("is_return_for_correction"))

    # Return for Correction always requires a comment
    if is_return and not comment:
        frappe.throw(_("A comment is required when returning a document for correction."))

    # Attachment check — configured per transition in the PM Workflow form
    if transition.get("require_attachment"):
        has_file = frappe.db.exists("File", {
            "attached_to_doctype": doc.doctype,
            "attached_to_name": doc.name,
        })
        if not has_file:
            frappe.throw(
                _("An attachment is mandatory before performing '{0}'. Please attach a supporting document and try again.").format(action),
                title=_("Attachment Required"),
            )

    doc.set(workflow.workflow_state_field, transition.next_state)

    next_state = next((s for s in workflow.states if s.state == transition.next_state), None)
    if not next_state:
        frappe.throw(_("Next workflow state not defined: {0}").format(transition.next_state))

    if next_state.update_field:
        doc.set(next_state.update_field, next_state.update_value)

    new_docstatus = DocStatus(next_state.doc_status or 0)

    # Return for Correction: if document is submitted, revert to draft so submitter can edit
    if is_return and doc.docstatus.is_submitted():
        new_docstatus = DocStatus(0)

    # The document's own hooks run inside the save/submit/cancel below and cannot otherwise see
    # which action moved it or the comment given with it (the comment is only recorded after) -- a
    # client app that keeps the reason on the document itself reads it from here.
    doc.flags.pm_workflow_action = action
    doc.flags.pm_workflow_comment = comment

    # read before the move: who raised it, and what status it had, decide the initiator's notice
    old_docstatus = int(doc.docstatus or 0)
    submitter_before = get_original_submitter(doc) or doc.owner

    _update_docstatus(doc, new_docstatus)

    if is_return:
        comment_html = (
            "<div style='padding:8px;background:#fff3e0;border-left:4px solid #ff9800;border-radius:4px;'>"
            "<strong style='color:#e65100;'>↩ Returned for Correction</strong> "
            f"<span style='color:#555;'>by {frappe.get_cached_value('User', user, 'full_name') or user}</span></div>"
        )
        if comment:
            comment_html += (
                "<div style='margin-top:8px;padding:8px;background:#fff8e1;"
                "border-left:4px solid #ffc107;border-radius:4px;'>"
                f"<strong style='color:#f57f17;'>✏ Reason:</strong> <em style='color:#555;'>{comment}</em></div>"
            )
        # Notify the original submitter
        submitter = get_original_submitter(doc) or doc.owner
        if submitter and submitter != user:
            _notify_return_for_correction(doc, submitter, user, comment)
            from .api.approval_outcome import notify_returned_by_email

            notify_returned_by_email(doc, submitter, user, comment)
    else:
        color_map = {
            0: {"bg": "#fff3cd", "border": "#ffc107", "text": "#856404", "icon": "⊙"},
            1: {"bg": "#e8f5e9", "border": "#4caf50", "text": "#2e7d32", "icon": "✓"},
            2: {"bg": "#ffebee", "border": "#f44336", "text": "#c62828", "icon": "✕"},
        }
        style = color_map.get(int(next_state.doc_status or 0), color_map[0])
        comment_html = (
            f"<div style='padding:8px;background:{style['bg']};border-left:4px solid {style['border']};border-radius:4px;'>"
            f"<strong style='color:{style['text']}'>{style['icon']} Moved to</strong> "
            f"<span style='color:#1565c0;font-weight:bold;'>{next_state.state}</span></div>"
        )
        if comment:
            comment_html += (
                "<div style='margin-top:8px;padding:8px;background:#e3f2fd;"
                "border-left:4px solid #2196f3;border-radius:4px;'>"
                f"<strong style='color:#1565c0;'>💬 Note:</strong> <em style='color:#666;'>{comment}</em></div>"
            )

    comment_html += _behalf_note(user, transition, doc)
    doc.add_comment("Workflow", comment_html)

    if not is_return:
        # Reject, final approval and cancellation always reach the person who raised it; the
        # steps in between only when PM Settings asks. Never stops the move itself.
        from .api.approval_outcome import notify_initiator

        notify_initiator(doc, action, comment, current_state, next_state, old_docstatus, user,
                         submitter_before)
    return doc


def _behalf_note(user: str, transition, doc) -> str:
    """"On behalf of X", when a substitute acted through a role they do not hold themselves. The
    record named only the substitute, so nobody could later say under what authority."""
    if transition.get("approver_type") != "Role" or transition.get("allowed") in frappe.get_roles(user):
        return ""
    try:
        from .api.approver_away import covering_for_doc

        original = covering_for_doc(user, transition.get("allowed"), doc)
    except Exception:
        frappe.clear_last_message()
        return ""
    if not original:
        return ""
    name = frappe.get_cached_value("User", original, "full_name") or original
    return "<div style='margin-top:4px;color:#555;'>" + _("On behalf of {0}").format(escape_html(name)) + "</div>"


def _notify_return_for_correction(doc, submitter: str, returned_by: str, reason: str):
    """Send a Notification Log + email to the submitter when a document is returned."""
    try:
        frappe.get_doc({
            "doctype": "Notification Log",
            "subject": _("Document returned for correction: {0} {1}").format(doc.doctype, doc.name),
            "for_user": submitter,
            "document_type": doc.doctype,
            "document_name": doc.name,
            "type": "Alert",
            "from_user": returned_by,
            "email_content": _(
                "{0} has returned {1} {2} for correction.<br><br>"
                "<strong>Reason:</strong> {3}"
            ).format(
                frappe.get_cached_value("User", returned_by, "full_name") or returned_by,
                doc.doctype,
                doc.name,
                reason or _("No reason provided"),
            ),
        }).insert(ignore_permissions=True)
    except Exception:
        frappe.log_error("PM Workflow: failed to send return-for-correction notification")


def _update_docstatus(doc, new_docstatus: DocStatus) -> None:
    if doc.docstatus.is_draft() and new_docstatus.is_draft():
        doc.save()
    elif doc.docstatus.is_draft() and new_docstatus.is_submitted():
        doc.submit()
    elif doc.docstatus.is_submitted() and new_docstatus.is_submitted():
        doc.save()
    elif doc.docstatus.is_submitted() and new_docstatus.is_cancelled():
        doc.cancel()
    else:
        frappe.throw(_("Illegal Document Status transition"))


# ─── Admin Reassignment ───────────────────────────────────────────────────────

@frappe.whitelist()
def reassign_workflow_approver(
    doctype: str, docname: str, new_approver: str, reason: str = ""
) -> dict:
    """
    Admin reassigns the pending PM Workflow Action for a document to a new approver.
    Creates an audit comment and notifies the new approver.

    Only System Managers and HR Managers may reassign. The new approver can act on the approval
    from then on, even without the role its step asks for; handing it to someone who lacks that
    role is limited to System Managers, because it grants the authority along with the document.
    """
    if not frappe.db.exists("User", new_approver):
        frappe.throw(_("User '{0}' does not exist.").format(new_approver))

    allowed_roles = {"System Manager", "HR Manager"}
    if not allowed_roles.intersection(set(frappe.get_roles())):
        frappe.throw(_("Only System Managers or HR Managers can reassign approvers."))

    # the role alone is not sight of the document: ask before anything about it is said back
    if not frappe.has_permission(doctype, "read", doc=docname):
        frappe.throw(
            _("You do not have permission to open {0} {1}.").format(_(doctype), docname),
            frappe.PermissionError,
        )

    # Find the open workflow action for this document
    action_name = frappe.db.get_value(
        "PM Workflow Action",
        {"reference_doctype": doctype, "reference_name": docname, "status": "Open"},
        "name",
    )
    if not action_name:
        frappe.throw(_("No open workflow action found for {0} {1}.").format(doctype, docname))

    old_approver = frappe.db.get_value("PM Workflow Action", action_name, "assigned_to") or _("(role-based)")

    action_doc = frappe.get_doc("PM Workflow Action", action_name)
    doc = frappe.get_doc(doctype, docname)

    # Handing an approval to someone who holds none of the roles its step asks for hands them the
    # authority as well (see get_allowed_transitions_for_user), and that is a System Manager's
    # call. Anyone else the button is offered to, an HR Manager for one, may still redirect an
    # approval to a user who could already act on it, which is all the button used to do. Refusing
    # here beats what used to happen instead: the document in the new approver's inbox, with
    # Approve and Reject drawn there and no way to use them.
    workflow = get_workflow(doctype, docname, doc=doc, throw=False)
    can_already_act = bool(
        workflow
        and get_allowed_transitions_for_user(workflow.name, action_doc.workflow_state, new_approver, doc)
    )
    grants_authority = not can_already_act
    has_stamp_column = frappe.db.has_column("PM Workflow Action", "is_reassigned")
    if grants_authority:
        if "System Manager" not in set(frappe.get_roles()):
            frappe.throw(
                _("%s holds none of the roles this approval step needs. Only a System Manager can hand "
                  "an approval to someone who does not.") % new_approver,
                title=_("Cannot Reassign"),
            )
        if not has_stamp_column:
            frappe.throw(
                _("This site has not been migrated for the reassignment change yet, so an approval "
                  "cannot be handed to a user who lacks the step's role. Run bench migrate first."),
                title=_("Migrate Required"),
            )
        # The authority handed over is the workflow's; the document's own permissions are not
        # touched, and every transition ends in a save. Someone who cannot edit the document
        # could be handed the approval and still get "Not Permitted" on the form.
        if not frappe.has_permission(doctype, "write", doc=doc, user=new_approver):
            frappe.throw(
                _("%(user)s has no permission to edit this %(doctype)s, so they could not act on it even "
                  "if the approval were handed to them.") % {"user": new_approver, "doctype": _(doctype)},
                title=_("Cannot Reassign"),
            )

    # Update the action — replace permitted_roles so the permission query
    # only exposes the new approver (not the previous role holders).
    action_doc.assigned_to = new_approver
    action_doc.status = "Open"
    action_doc.set("permitted_roles", [
        {"approver_type": "User", "approver": new_approver}
    ])
    if has_stamp_column:
        # The stamp is what lets the assignee act without the role. Matrix-routed actions are also
        # pinned to a named user and must not gain that, so only this function writes it.
        action_doc.is_reassigned = 1
        action_doc.reassigned_by = frappe.session.user
    action_doc.save(ignore_permissions=True)

    # Add an audit comment on the document
    doc.add_comment(
        "Workflow",
        (
            f"<div style='padding:8px;background:#e3f2fd;border-left:4px solid #2196f3;border-radius:4px;'>"
            f"<strong>🔄 Approver Reassigned</strong><br>"
            f"From: <em>{old_approver}</em> → To: <em>{new_approver}</em><br>"
            f"By: {frappe.session.user}"
            + (f"<br>Reason: {reason}" if reason else "")
            + ("<br><em>Can act on this step without holding its role.</em>" if grants_authority else "")
            + "</div>"
        ),
    )

    # Email notification to new approver
    try:
        frappe.sendmail(
            recipients=[new_approver],
            subject=f"Approval Reassigned to You — {doctype}: {docname}",
            message=(
                f"<p>Dear {new_approver},</p>"
                f"<p>An approval for <strong>{doctype}: {docname}</strong> has been reassigned to you by {frappe.session.user}.</p>"
                + (f"<p>Reason: {reason}</p>" if reason else "")
                + f"<p><a href='{frappe.utils.get_url()}/app/{frappe.utils.slug(doctype)}/{docname}'>Open Document</a></p>"
            ),
        )
    except Exception:
        # Email is best-effort; log but don't block the reassignment
        frappe.log_error(
            title=f"PM Workflow: reassignment email failed for {doctype} {docname}",
            message=frappe.get_traceback(),
        )

    frappe.db.commit()
    return {
        "success": True,
        "action": action_name,
        "old_approver": old_approver,
        "new_approver": new_approver,
        "grants_authority": grants_authority,
    }


@frappe.whitelist()
def get_pending_workflow_action(doctype: str, docname: str) -> dict | None:
    """
    Return the pending PM Workflow Action for a document, including the
    resolved approver name (useful for showing in the form UI).
    """
    # it names people: only for somebody who may open the document anyway
    if not (doctype and docname) or not frappe.has_permission(doctype, "read", doc=docname):
        return None

    action = frappe.db.get_value(
        "PM Workflow Action",
        {"reference_doctype": doctype, "reference_name": docname, "status": "Open"},
        ["name", "assigned_to", "for_submitter", "workflow_state"],
        as_dict=True,
    )
    if not action:
        return _stranded_notice(doctype, docname)

    if action.assigned_to:
        action["assigned_to_name"] = frappe.db.get_value("User", action.assigned_to, "full_name")

    # Always return the role(s) from permitted_roles so the form banner can show
    # "Pending with: Stock Manager" even when no specific user is assigned.
    action["pending_roles"] = frappe.get_all(
        "PM Workflow Action Permitted Role",
        filters={"parent": action.name, "approver_type": "Role"},
        pluck="approver",
    )

    # Who, by name: the named approver, or each role's holders who may open this document
    # ("any of N" past three). `no_eligible_approver` when nobody can act -- the document is
    # waiting on no one. Cached briefly: the banner is drawn on every refresh of the form.
    try:
        cache_key = "pm_banner_who::%s::%s" % (action.name, frappe.db.get_value(doctype, docname, "modified"))
        who = frappe.cache().get_value(cache_key)
        if who is None:
            from .api.approval_requests import approver_picture, describe_picture

            picture = approver_picture(action, frappe.get_doc(doctype, docname))
            who = {"holders_text": describe_picture(picture),
                   "no_eligible_approver": not picture["eligible"]}
            frappe.cache().set_value(cache_key, who, expires_in_sec=300)
        action.update(who)
    except Exception:
        frappe.clear_last_message()

    return action


def _stranded_notice(doctype: str, docname: str) -> dict | None:
    """Waiting at an approval step with no action row, so on nobody's approvals page. My Requests
    flagged such a document; its own form showed nothing at all."""
    from .api.approval_requests import stranded_documents
    from .api.approvals import _hidden_doctypes

    try:
        # a type kept off the approvals page is handled somewhere else
        if doctype in _hidden_doctypes():
            return None
        found = stranded_documents(doctype=doctype, names=[docname])
    except Exception:
        frappe.clear_last_message()
        return None
    return {"stranded": 1, "workflow_state": found[0].state} if found else None


# ─── Bulk approval ────────────────────────────────────────────────────────────

@frappe.whitelist()
def bulk_workflow_approval(docnames, doctype: str, action: str):
    docnames = json.loads(docnames)
    if len(docnames) < 20:
        _bulk_workflow_action(docnames, doctype, action)
    elif len(docnames) <= 500:
        frappe.msgprint(_(f"Bulk {action} enqueued for background processing."), alert=True)
        frappe.enqueue(
            _bulk_workflow_action,
            docnames=docnames,
            doctype=doctype,
            action=action,
            queue="short",
            timeout=1000,
        )
    else:
        frappe.throw(_("Bulk approval is limited to 500 documents at a time."))


def _bulk_workflow_action(docnames, doctype, action):
    failed, success = defaultdict(list), defaultdict(list)
    frappe.clear_messages()
    for idx, name in enumerate(docnames, 1):
        try:
            _show_progress(docnames, _(f"Applying: {action}"), idx, name)
            apply_workflow(frappe.get_doc(doctype, name), action)
            frappe.db.commit()
            success[name].append({"message": "Success"})
        except Exception as exc:
            frappe.db.rollback()
            failed[name].append({"message": str(exc)})
            frappe.log_error(title=f"PM Workflow {action} failed for {doctype} {name}")
    _print_workflow_results(success, failed, doctype)


def _show_progress(docnames, message, i, description):
    n = len(docnames)
    if n >= 5:
        frappe.publish_progress(float(i) * 100 / n, title=message, description=description)


def _print_workflow_results(success, failed, doctype):
    if success:
        _print_workflow_log(success, _("Successful Transactions"), doctype, "green")
    if failed:
        _print_workflow_log(failed, _("Failed Transactions"), doctype, "red")


def _print_workflow_log(records, title, doctype, indicator):
    if not records:
        return
    msg = f"<h4>{title}</h4>"
    for doc, logs in records.items():
        html = f"<details><summary>{frappe.utils.get_link_to_form(doctype, doc)}</summary>"
        for log in logs:
            html += f"<div class='small text-muted' style='padding:2.5px'>{log.get('message')}</div>"
        html += "</details>"
        msg += html
    frappe.msgprint(msg, title=_("Workflow Status"), indicator=indicator, is_minimizable=True, realtime=True)


# ─── Workflow info (for JS) ───────────────────────────────────────────────────

@frappe.whitelist()
def get_workflow_info(doc: dict | str):
    if isinstance(doc, str):
        doc = json.loads(doc)

    workflow_name = get_workflow_name(doc.get("doctype"), doc.get("name"))
    if not workflow_name:
        return None

    workflow = frappe.get_cached_doc("PM Workflow", workflow_name)
    user = frappe.session.user
    user_roles = frappe.get_roles(user)

    workflow_state = get_doc_workflow_state(doc)
    if not workflow_state:
        workflow_state = workflow.transitions[0].state

    state = next((s for s in workflow.states if s.state == workflow_state), None)
    if state and cint(state.doc_status) != cint(doc.get("docstatus")):
        return None

    # Whether the workflow polices editing at all is now a tick box on the workflow, because
    # Allow Edit holds ONE role while a state can have several approvers. A Purchase Invoice at
    # Pending is approved by Purchase Assistant, Purchase Approver, Department Head, Branch Head,
    # Finance Manager or Vehicle Dept Head depending on its group and currency; naming one of
    # them left the other five able to approve a document they could not correct.
    #
    # Off (the default): editing follows the ordinary ERPNext permissions.
    # On: only the role on the current state may edit, exactly as before.
    if not cint(workflow.get("restrict_editing")):
        allow_edit = True
    else:
        allow_edit = False
        if state:
            if state.edit_permission_type == "User" and state.allow_edit == user:
                allow_edit = True
            elif state.edit_permission_type == "Role" and (state.allow_edit or "").strip() in user_roles:
                allow_edit = True

    result = {"workflow": workflow.as_dict(), "current_state": workflow_state}
    if allow_edit:
        result["allow_edit"] = allow_edit

    # Send the transitions with the workflow. The form used to ask for them in a second call
    # made from the first one's callback, so the toolbar sat unsettled for two round trips and
    # had twice as many chances to be painted with an answer meant for the document the user
    # had already navigated away from. A failure here is not worth losing the whole reply over:
    # the form falls back to its own lookup when the key is missing.
    try:
        result["transitions"] = get_transitions(doc, workflow.name, workflow_state)
    except Exception:
        frappe.clear_last_message()

    return result


@frappe.whitelist()
def get_common_transition_actions(docs, doctype: str):
    if isinstance(docs, str):
        docs = json.loads(docs)
    user = frappe.session.user
    common_actions = None
    for doc in docs:
        if not doc.get("doctype"):
            doc["doctype"] = doctype
        transitions = get_transitions(doc)
        actions = {t.get("action") for t in transitions if has_approval_access(user, doc, t)}
        common_actions = actions if common_actions is None else common_actions & actions
        if not common_actions:
            break
    return list(common_actions or [])


# ─── Condition evaluation ─────────────────────────────────────────────────────

def get_workflow_safe_globals():
    return dict(
        frappe=frappe._dict(
            db=frappe._dict(get_value=frappe.db.get_value, get_list=frappe.db.get_list),
            session=frappe.session,
            utils=frappe._dict(
                now_datetime=frappe.utils.now_datetime,
                add_to_date=frappe.utils.add_to_date,
                get_datetime=frappe.utils.get_datetime,
                now=frappe.utils.now,
            ),
        )
    )


def is_transition_condition_satisfied(transition, doc) -> bool:
    if not transition.condition:
        return True
    return frappe.safe_eval(
        transition.condition, get_workflow_safe_globals(), dict(doc=doc.as_dict())
    )


# ─── Validation ───────────────────────────────────────────────────────────────

# Doctypes where a document may only be submitted from a workflow state that carries
# doc_status = 1. Without this, ERPNext's own Submit button posts the document straight past
# the approval chain: validate_workflow() only compares the old and new workflow state, so a
# submit that leaves the state untouched (Pending → Pending) passes every check and the
# approval is skipped in silence. Seen on Journal Entry, where five Loyalty Reward Entry
# journals were posted while still sitting in Pending Dept awaiting Operations.
#
# Kept as an explicit list rather than "every doctype with a workflow": switching it on
# everywhere at once changes how every team submits, so widen it deliberately.
SUBMIT_GUARD_DOCTYPES = ("Journal Entry",)


def _guard_verdict(doc) -> dict:
    """The strongest opinion any resolver holds about submitting this document."""
    guard = {}
    for verdict in applicability_verdicts(doc.doctype, doc):
        if verdict.get("guard_submit"):
            guard["guard_submit"] = True
            guard["require_workflow"] = guard.get("require_workflow") or bool(
                verdict.get("require_workflow")
            )
            if verdict.get("message"):
                guard["message"] = verdict["message"]
    return guard


def validate_submit_state(doc, method=None):
    """Refuse a submit from a workflow state that is not a submitting state."""
    guard = _guard_verdict(doc)
    guarded_return = bool(guard.get("guard_submit"))
    if doc.doctype not in SUBMIT_GUARD_DOCTYPES and not guarded_return:
        return

    # A journal ERPNext raises and submits inside another document's own transaction - the credit
    # note behind a Payment Reconciliation, an exchange gain or loss - never has a draft stage
    # and never has an approver. Refusing it would abort the document the user is actually
    # working on, and nobody could approve it afterwards, so an approval chain has nothing to say
    # about it. ERPNext marks every one of these with is_system_generated.
    if cint(doc.get("is_system_generated")):
        return

    # Read the workflow off the document in hand. This runs at before_submit, which fires before
    # the row is inserted when a document is created and submitted in one step, so resolving it
    # by name would read a row that does not exist yet.
    workflow = get_workflow(doc.doctype, doc.name, doc=doc, throw=False)
    if not workflow:
        # A return that needs approval and has no workflow to approve it is refused rather
        # than let through: the setting says the approval is mandatory, and an unapproved
        # credit note is exactly what it exists to prevent.
        if guarded_return and guard.get("require_workflow"):
            frappe.throw(
                (
                    guard.get("message")
                    or _("{0} {1} needs approval, but no active PM Workflow covers it.").format(
                        _(doc.doctype), frappe.bold(doc.name)
                    )
                )
                + "<br><br>"
                + _("Ask a System Manager to configure the approval workflow for it."),
                title=_("Approval Required"),
            )
        # Nothing routes this doctype on this site, so there is no approval to protect.
        return

    state_name = doc.get(workflow.workflow_state_field)
    if not state_name and doc.get("name"):
        # The engine persists the initial state from on_update (pm_workflow_action.
        # process_workflow_actions), writing it straight to the row. A document created and
        # submitted inside one request has therefore already been stamped in the database while
        # the object in hand still carries nothing - and reading the object alone let such a
        # submit walk past the whole chain.
        state_name = frappe.db.get_value(doc.doctype, doc.name, workflow.workflow_state_field)

    if not state_name:
        # No state at all. For a document whose approval is optional this is nothing to refuse
        # over. For one the settings have made mandatory it is the opposite: unapproved is
        # exactly what it looks like.
        if guarded_return:
            _refuse_unapproved(doc, workflow, state_name)
        return

    state = next((s for s in workflow.states if s.state == state_name), None)
    if not state:
        if guarded_return:
            _refuse_unapproved(doc, workflow, state_name)
        return

    if cint(state.doc_status) == 1:
        return

    actions = sorted({
        t.action
        for t in workflow.transitions
        if t.state == state_name and t.action
    })
    frappe.throw(
        _("%(doctype)s %(name)s is at %(state)s and cannot be submitted directly — it still "
          "needs approval. Use %(actions)s instead.")
        % {
            "doctype": _(doc.doctype),
            "name": frappe.bold(doc.name),
            "state": frappe.bold(state_name),
            "actions": frappe.bold(", ".join(actions) or _("the workflow action")),
        },
        title=_("Approval Required"),
    )


def reset_inherited_state(doc, method=None):
    """A new draft starts its approval at the workflow's draft state, not at a copied final one.

    Amending copies every field of the cancelled document - frappe's copy_doc skips the no_copy
    check when it amends - so an amendment arrived carrying the original's last state: "Approved",
    a submitting state, on a document still at docstatus 0. The form then found the state
    incompatible with the draft (get_workflow_info answers nothing), offered no workflow action to
    anyone and left ERPNext's own Submit button in place. Core Frappe resets this for its own
    Workflow on the client (form/workflow.js set_default_state); PM Workflow never did. Steel Force
    met it as Purchase Invoice 30020000014-1 and Journal Entry ACC-JV-2026-04298-1, both drafts
    at "Approved" and both amendments.

    An amendment is a new document, so it is approved from the start whatever state it copied.
    Any other new draft keeps a state set on purpose as long as that state belongs to a draft; only
    one carrying a submitted or cancelled state is reset. A blank state is left to the engine,
    which stamps the first state on insert (process_workflow_actions).
    """
    if cint(doc.get("docstatus")) != 0:
        return
    if doc.doctype not in _get_active_workflow_doctypes():
        return

    # before_insert runs before the row exists, so the workflow is read off the document in hand.
    workflow = get_workflow(doc.doctype, doc.get("name"), doc=doc, throw=False)
    if not workflow:
        return
    field = workflow.workflow_state_field
    if not field or not doc.meta.has_field(field):
        return
    current = doc.get(field)
    if not current:
        return

    # The first state a draft can be in. A workflow that only governs submitted documents (the
    # Sales Order / Quotation cancellation flows start at "Submitted") has none: nothing to reset to.
    draft_state = next((s.state for s in workflow.states if cint(s.doc_status) == 0), None)
    if not draft_state or current == draft_state:
        return

    if not doc.get("amended_from"):
        state = next((s for s in workflow.states if s.state == current), None)
        if not state or cint(state.doc_status) == 0:
            return

    doc.set(field, draft_state)


def _refuse_unapproved(doc, workflow, state_name):
    """Refuse a document that must be approved but carries no submitting state."""
    frappe.throw(
        _("%(doctype)s %(name)s needs approval before it can be submitted. Use the %(workflow)s "
          "actions on the form.")
        % {
            "doctype": _(doc.doctype),
            "name": frappe.bold(doc.name),
            "workflow": frappe.bold(workflow.name),
        },
        title=_("Approval Required"),
    )


def validate_workflow(doc):
    workflow = get_workflow(doc.doctype, doc.name)
    current_state = None
    if getattr(doc, "_doc_before_save", None):
        current_state = doc._doc_before_save.get(workflow.workflow_state_field)
    next_state = doc.get(workflow.workflow_state_field)

    if not next_state:
        next_state = workflow.states[0].state
        doc.set(workflow.workflow_state_field, next_state)
    if not current_state:
        current_state = workflow.states[0].state

    state_row = [s for s in workflow.states if s.state == current_state]
    if not state_row:
        frappe.throw(_("{0} is not a valid Workflow State.").format(frappe.bold(current_state)))

    if current_state != next_state:
        bold_current = frappe.bold(current_state)
        bold_next = frappe.bold(next_state)
        if not doc._doc_before_save:
            frappe.throw(_("Workflow State transition not allowed from {0} to {1}").format(bold_current, bold_next))
        transitions = get_transitions(doc._doc_before_save)
        if not [t for t in transitions if t.next_state == next_state]:
            frappe.throw(_("Workflow State transition not allowed from {0} to {1}").format(bold_current, bold_next))


@frappe.whitelist()
def can_cancel_document(doctype: str, docname: str = None) -> bool:
    workflow = get_workflow(doctype, docname)
    cancel_states = {s.state for s in workflow.states if s.doc_status == "2"}
    if not cancel_states:
        return True
    return not any(t.next_state in cancel_states for t in workflow.transitions)


def set_workflow_state_on_action(doc, workflow_name: str, action: str):
    workflow = frappe.get_doc("PM Workflow", workflow_name)
    field = workflow.workflow_state_field
    for state in workflow.states:
        if state.state == doc.get(field) and doc.docstatus == cint(state.doc_status):
            return
    action_map = {"update_after_submit": "1", "submit": "1", "cancel": "2"}
    docstatus = action_map.get(action)
    for state in workflow.states:
        if state.doc_status == docstatus:
            doc.set(field, state.state)
            return


@frappe.whitelist()
def get_diagram_data(workflow_name: str) -> dict:
    """Return states + transitions for SVG diagram rendering."""
    wf = frappe.get_doc("PM Workflow", workflow_name)
    states = [
        {
            "name": s.state,
            "doc_status": s.doc_status,
            "is_optional_state": getattr(s, "is_optional_state", 0),
        }
        for s in (wf.states or [])
    ]
    transitions = [
        {
            "from_state": t.state,
            "to_state": t.next_state,
            "action": t.action,
            "is_return": cint(getattr(t, "is_return_for_correction", 0)),
            "allowed": t.allowed,
        }
        for t in (wf.transitions or [])
    ]
    return {"states": states, "transitions": transitions, "workflow_name": workflow_name}
