# permission_manager/permission_manager/api/cancelled_links.py
"""Which documents on the approvals page point at something cancelled.

Frappe refuses to save a document that links to a cancelled one ("Cannot link cancelled
document"), so neither Approve nor Reject can go through, and nothing said so until the click.
This is the same rule as `Document._validate_links`, read for many documents at once: queries go
by doctype and link field, never one per document.
"""

import frappe
from frappe.utils import cstr

BATCH = 500


def cancelled_links_of(pairs) -> dict:
    """(doctype, name) -> [{"doctype": ..., "name": ...}] it links to that are cancelled.

    Drafts of submittable doctypes only: Frappe checks nobody else's links for cancellation, and
    granting a cancellation request on a submitted document does not check links at all. A doctype
    that cannot be read this way is noted and left unflagged rather than failing the page.
    """
    by_doctype: dict = {}
    for doctype, docname in pairs:
        if doctype and docname:
            by_doctype.setdefault(doctype, set()).add(docname)

    # target doctype -> {target name: the documents that link to it}
    refs: dict = {}
    for doctype, names in by_doctype.items():
        try:
            meta = frappe.get_meta(doctype)
        except Exception:
            # not a doctype that can be read: nothing to say about it, as `_doc_facts` does
            frappe.clear_last_message()
            continue
        try:
            _collect(meta, sorted(names), refs)
        except Exception:
            _skipped(doctype)

    found: dict = {}
    for target, wanted in refs.items():
        try:
            for batch in _batches(sorted(wanted)):
                for name in frappe.get_all(target, filters={"name": ["in", batch], "docstatus": 2},
                                           pluck="name"):
                    for key in wanted.get(name, ()):
                        found.setdefault(key, set()).add((target, name))
        except Exception:
            _skipped(target)

    return {key: [{"doctype": doctype, "name": name} for doctype, name in sorted(links)]
            for key, links in found.items()}


def _skipped(doctype: str) -> None:
    """Leave this doctype unflagged. Written to the log file, not an Error Log document: this runs
    on every page load, and reporting a failure must not be able to fail the page too."""
    frappe.clear_last_message()
    frappe.logger("permission_manager").warning(
        "Cancelled-link check skipped for %s", doctype, exc_info=True)


def _collect(meta, names: list, refs: dict) -> None:
    """Note every link the drafts among `names` make to a submittable doctype."""
    doctype = meta.name
    if not meta.is_submittable:
        return

    own = _link_fields(meta)
    drafts = []
    for batch in _batches(names):
        for row in frappe.get_all(doctype, filters={"name": ["in", batch], "docstatus": 0},
                                  fields=["name"] + _columns(own)):
            drafts.append(row.name)
            _note(refs, (doctype, row.name), row, own)

    for table in meta.get_table_fields():
        if not drafts or table.get("is_virtual"):
            continue
        child = frappe.get_meta(table.options)
        fields = [] if child.get("is_virtual") else _link_fields(child)
        if not fields:
            continue
        for batch in _batches(drafts):
            for row in frappe.get_all(
                table.options,
                filters={"parent": ["in", batch], "parenttype": doctype,
                         "parentfield": table.fieldname},
                fields=["parent"] + _columns(fields),
            ):
                _note(refs, (doctype, row.parent), row, fields)


def _link_fields(meta) -> list:
    """The Link and Dynamic Link fields that can end up pointing at a cancelled document."""
    fields = []
    for df in meta.get_link_fields() + meta.get("fields", {"fieldtype": ("=", "Dynamic Link")}):
        if df.fieldname == "amended_from" or df.get("is_virtual"):
            continue
        if df.fieldtype == "Link" and not _is_submittable(df.options):
            continue
        if df.fieldtype == "Dynamic Link" and not meta.get_field(df.options):
            continue
        fields.append(df)
    return fields


def _columns(fields: list) -> list:
    columns = []
    for df in fields:
        columns.append(df.fieldname)
        if df.fieldtype == "Dynamic Link":
            columns.append(df.options)  # the field naming the doctype
    return list(dict.fromkeys(columns))


def _note(refs: dict, key: tuple, row, fields: list) -> None:
    for df in fields:
        value = row.get(df.fieldname)
        if not value:
            continue
        target = df.options if df.fieldtype == "Link" else row.get(df.options)
        if target and _is_submittable(target):
            refs.setdefault(target, {}).setdefault(cstr(value), set()).add(key)


def _is_submittable(doctype: str) -> bool:
    if not doctype:
        return False
    try:
        return bool(frappe.get_meta(doctype).is_submittable)
    except Exception:
        # a Dynamic Link holding something that is not a doctype
        frappe.clear_last_message()
        return False


def _batches(values: list):
    for start in range(0, len(values), BATCH):
        yield values[start:start + BATCH]
