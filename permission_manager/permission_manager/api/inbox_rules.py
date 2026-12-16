# permission_manager/permission_manager/api/inbox_rules.py
"""The rules the approvals page lives by, in one place and free of the database.

Which button means "approve", which means "reject", which one a bulk run may press, when a
reason is required and when the server is going to refuse before anyone clicks. The page used
to decide some of this by list position (bulk reject pressed whatever action sat second, so a
document offering Approve, Query, Reject got "Query") and some of it not at all (a comment the
engine insists on was marked optional). The server works it out here and sends the answer with
each row, so the page, the bulk run and the engine agree.

Pure functions only: importable and testable without a site.
"""

import re

# Words that make an action a "yes". Matched as whole words, case-insensitive.
_APPROVE_RE = re.compile(
    r"\b(accept|approve|approved|authori[sz]e|sanction|confirm|verify|complete|done|pass|submit)\b",
    re.IGNORECASE,
)
# Words that make an action a "no" for the purpose of a BULK reject. Deliberately narrower than
# the red button colour: "Cancel" is red on screen, but at a cancellation-request state it is the
# action that GRANTS the request, so a bulk reject must never press it.
_REJECT_RE = re.compile(r"\b(reject|decline|refuse|deny)\b", re.IGNORECASE)
# Anything the page paints red. Includes the words above plus cancel / return.
_NEGATIVE_RE = re.compile(r"\b(reject|decline|cancel|return|refuse|deny)\b", re.IGNORECASE)
# Actions that send a document back to the person who raised it, so they owe that person a
# reason. Not "Cancel": at a cancellation-request state that is the action granting the request.
_NEEDS_REASON_RE = re.compile(r"\b(reject|decline|refuse|deny|return)\b", re.IGNORECASE)

# Category keywords. The state is matched by whole word: a substring test put "Ready to pay"
# under Acknowledgement because "ready" contains "read".
_ACK_WORDS = ("acknowledge", "accept", "receive", "noted", "confirm", "read")
_APPROVE_WORDS = ("approve", "review", "verify", "validate", "authoris", "authoriz", "sanction", "forward")
# Each word must START a word of the state ("Goods Received", "Accepted" still count); "read" alone
# must BE the word, since "ready", "already" and "spread" start or contain it.
_ACK_STATE_RE = re.compile(r"\b(acknowledg|accept|receiv|noted|confirm)|\bread\b", re.IGNORECASE)
# the approval words are stems ("authoris" for authorised/authorisation), so they only need to
# START a word
_APPROVE_STATE_RE = re.compile(r"\b(" + "|".join(_APPROVE_WORDS) + r")", re.IGNORECASE)

APPROVAL = "Approval Pending"
DECISION = "Decision Pending"
ACKNOWLEDGEMENT = "Acknowledgement Pending"
CATEGORY_ORDER = [APPROVAL, DECISION, ACKNOWLEDGEMENT]


def is_approve_action(action: str) -> bool:
    """A "yes" button. An action that also reads as a no ("Approve Rejection") is not one."""
    name = action or ""
    return bool(_APPROVE_RE.search(name)) and not _NEGATIVE_RE.search(name)


def is_reject_action(action: str) -> bool:
    """A "no" a bulk reject may press: Reject / Decline / Refuse / Deny, never Cancel."""
    return bool(_REJECT_RE.search(action or ""))


def is_negative_action(action: str) -> bool:
    """Anything painted red: the above plus Cancel and Return."""
    return bool(_NEGATIVE_RE.search(action or ""))


def categorize(state: str, action_names) -> str:
    """Which heading a pending row sits under.

    Action names are compared whole (an action called exactly "Accept" is an acknowledgement);
    the state is matched by whole word so "Ready to pay" no longer lands under Acknowledgement.
    Decision Pending stays the fallback.
    """
    state = state or ""
    acts = [(a or "").strip().lower() for a in (action_names or [])]

    if any(k in acts for k in _ACK_WORDS) or _ACK_STATE_RE.search(state):
        return ACKNOWLEDGEMENT
    if any(k in acts for k in _APPROVE_WORDS) or _APPROVE_STATE_RE.search(state):
        return APPROVAL
    return DECISION


def requires_comment(action: str, transition) -> bool:
    """Whether the page must ask for a reason before applying this action.

    The engine itself only insists for a return for correction, but a transition can carry its
    own Require Comment flag (the form already honours it), and a rejection without a reason
    reaches the person who raised the document as "no reason given".
    """
    transition = transition or {}
    return bool(
        _truthy(transition.get("require_comment"))
        or _truthy(transition.get("is_return_for_correction"))
        or _NEEDS_REASON_RE.search(action or "")
    )


def self_approval_blocked(transition, user: str, doc_owner: str) -> bool:
    """Mirror of workflow.has_approval_access: would the engine refuse this user because they
    raised the document themselves?"""
    if not transition or user == "Administrator" or not doc_owner:
        return False
    return not _truthy(transition.get("allow_self_approval")) and user == doc_owner


def pick_transitions(transitions, holds) -> list:
    """One transition per action name: the one the engine would apply.

    The engine keeps the transitions this user may use, drops those whose condition the document
    fails, and applies the first that is left under the action's name. Taking the first listed
    instead described the wrong branch wherever one action goes two ways ("Approve" to the CFO
    above a limit, straight to Approved below it).

    `holds(transition)` answers a condition. None means conditions are not applied, which is how
    the engine treats Administrator.
    """
    picked: dict = {}
    for t in transitions or []:
        action = t.get("action")
        if not action or action in picked:
            continue
        if holds is not None and t.get("condition") and not holds(t):
            continue
        picked[action] = t
    return list(picked.values())


def pick_bulk_actions(actions, meta) -> dict:
    """The action a bulk approve and a bulk reject would press on this row, or "" for none.

    Chosen by meaning, never by position. An action the engine will refuse for this user (their
    own document) is never chosen, and neither is one that needs a file the document does not
    carry -- a bulk run cannot attach anything -- nor any on a document linking to a cancelled one.
    """
    meta = meta or {}

    def usable(name):
        m = meta.get(name) or {}
        return not (m.get("self_blocked") or m.get("attachment_missing") or m.get("cancelled_link"))

    approve = next((a for a in actions or [] if is_approve_action(a) and usable(a)), "")
    reject = next((a for a in actions or [] if is_reject_action(a) and usable(a)), "")
    if not reject:
        # a workflow whose only way back is a return for correction
        reject = next(
            (a for a in actions or [] if (meta.get(a) or {}).get("is_return") and usable(a)), ""
        )
    return {"approve": approve, "reject": reject}


# ─── What is really waiting on somebody ──────────────────────────────────────
# A PM Workflow Action is opened for every state that has a way out, so an unsent draft, a rejected
# document back with its author and a submitted order somebody MAY ask to cancel all had one, and
# all of them were counted as "Waiting on you".

_DECISION_RE = re.compile(
    r"\b(accept|acknowledge|approve|authori[sz]e|confirm|decline|deny|refuse|reject|return|review|"
    r"sanction|verify)\b",
    re.IGNORECASE,
)
# an action that only asks for something to start
_ASKING_RE = re.compile(r"^\s*(send|request|resubmit|re-submit|reopen|re-open)\b", re.IGNORECASE)


def is_decision_action(action: str) -> bool:
    """An answer an approver gives. "Send for Approval" is not one: "Approval" is not "Approve"."""
    return bool(_DECISION_RE.search(action or ""))


def is_approval_step(actions, state_is_start: bool, meta=None) -> bool:
    """Is this a step somebody decides at, going by the actions that leave it?

    `state_is_start` is the workflow's first state or one a document is sent back to: there, only
    an answer counts. Further along, anything counts except merely asking for something to start
    ("Send for Approval" on an already approved master).
    """
    meta = meta or {}
    actions = [a for a in actions or [] if a]
    if any(is_decision_action(a) or _truthy((meta.get(a) or {}).get("is_return")) for a in actions):
        return True
    if state_is_start:
        return False
    return any(not _ASKING_RE.search(a) for a in actions)


def row_bucket(actions, meta, *, state_is_start: bool, docstatus: int, is_waiting: bool,
               input_only: bool, is_adhoc: bool = False) -> str:
    """Where an open action belongs on the page, for the person looking at it.

    "decide"    waiting on them: the only rows listed as pending and counted
    "forwarded" they handed it to somebody else
    "prepare"   a draft, or one sent back, that still has to be sent
    "optional"  nothing waits: a finished document somebody may ask to change
    "blocked"   nothing they can press (not their step, or their own document)
    """
    meta = meta or {}
    if is_waiting:
        return "forwarded"
    # a reviewer asked for input answers it whatever the document offers: nothing moves
    if input_only:
        return "decide"
    usable = [a for a in actions or [] if a and not (meta.get(a) or {}).get("self_blocked")]
    if not usable:
        return "blocked"
    # forwarded to them by name: somebody asked, whatever the step is called
    if is_adhoc or is_approval_step(usable, state_is_start, meta):
        return "decide"
    if state_is_start and not _truthy(docstatus):
        return "prepare"
    return "optional"


# Listed so their author can follow them, but moved on the Warehouse Dashboard only.
_NO_WITHDRAW = {"Stock Entry"}


def offers_withdraw(doctype: str, *, team: bool, docstatus: int, has_open_action: bool,
                    has_draft_start: bool) -> bool:
    """Whether My Requests offers to pull this document back to its first state."""
    if doctype in _NO_WITHDRAW:
        return False
    return bool(not team and not _truthy(docstatus) and has_open_action and has_draft_start)


# ─── What a workflow note says ───────────────────────────────────────────────

_MOVED_RE = re.compile(r"Moved to\s*</strong>\s*<span[^>]*>(.*?)</span>", re.IGNORECASE | re.DOTALL)
_EM_RE = re.compile(r"<em[^>]*>(.*?)</em>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")


def read_move_comment(html: str) -> tuple:
    """(what happened, what was said) from a Workflow comment the engine wrote, or ("", "")."""
    html = html or ""
    moved = _MOVED_RE.search(html)
    if moved:
        outcome = _TAG_RE.sub("", moved.group(1)).strip()
    elif "Returned for Correction" in html:
        outcome = "Returned for correction"
    elif "Withdrawn" in html:
        outcome = "Withdrawn"
    else:
        return "", ""
    note = _EM_RE.search(html)
    return outcome, _TAG_RE.sub("", note.group(1)).strip() if note else ""


def _truthy(value) -> bool:
    try:
        return bool(int(value or 0))
    except (TypeError, ValueError):
        return bool(value)
