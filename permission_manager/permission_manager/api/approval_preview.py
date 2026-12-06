# permission_manager/permission_manager/api/approval_preview.py
"""What an approver decides on, without opening the document.

The inline preview showed at most eight short fields and skipped every text field, every table
and every attachment -- so the remarks, the justification, the lines being bought and the quote
the workflow insists on were exactly what an approver could not see from the page. This sends
those, read with the approver's own permissions.
"""

import frappe
from frappe import _
from frappe.utils import cint, cstr, strip_html

#: Table fields read first when a doctype has several (the lines a person thinks of as "the
#: document"); otherwise the first table that has rows.
_PREFERRED_TABLES = ("items", "accounts", "references", "expenses", "deductions", "time_logs")
_TEXT_TYPES = ("Small Text", "Text", "Long Text", "Text Editor", "Markdown Editor")
_SKIP_TEXT = {"address_display", "shipping_address", "company_address_display",
              "dispatch_address", "billing_address_display", "other_charges_calculation",
              "contact_display", "in_words", "base_in_words", "terms"}

MAX_NOTES = 4
MAX_NOTE_CHARS = 600
MAX_ROWS = 5
MAX_COLUMNS = 5
MAX_COMMENTS = 5


def _fmt(value, df=None, doc=None) -> str:
    if value in (None, ""):
        return ""
    try:
        return strip_html(cstr(frappe.format_value(value, df, doc=doc)))
    except Exception:
        return cstr(value)


@frappe.whitelist()
def get_approval_preview(doctype: str, docname: str) -> dict:
    if not frappe.has_permission(doctype, "read", doc=docname):
        frappe.throw(_("Not permitted to read {0} {1}").format(_(doctype), docname), frappe.PermissionError)

    doc = frappe.get_doc(doctype, docname)
    # fields (and child columns) above the caller's permission level are removed, as the form does
    doc.apply_fieldlevel_read_permissions()
    meta = frappe.get_meta(doctype)

    # notes: remarks, justification, instructions -- whatever text the person who raised it wrote
    notes = []
    for df in meta.fields:
        if df.fieldtype not in _TEXT_TYPES or df.hidden or df.fieldname in _SKIP_TEXT:
            continue
        # addresses are printed blocks, not something the person who raised it wrote
        if "address" in df.fieldname or df.fieldname.endswith("_display"):
            continue
        text = strip_html(cstr(doc.get(df.fieldname))).strip()
        if not text:
            continue
        notes.append({"label": _(df.label or df.fieldname),
                      "text": text[:MAX_NOTE_CHARS] + ("…" if len(text) > MAX_NOTE_CHARS else "")})
        if len(notes) >= MAX_NOTES:
            break

    # the lines: the first few rows of the main table, in the columns its list view shows
    table = None
    tables = [df for df in meta.get_table_fields() if not df.hidden and doc.get(df.fieldname)]
    for name in _PREFERRED_TABLES:
        table = next((df for df in tables if df.fieldname == name), None)
        if table:
            break
    table = table or (tables[0] if tables else None)

    lines = None
    if table:
        child_meta = frappe.get_meta(table.options)
        columns = [df for df in child_meta.fields
                   if cint(df.in_list_view) and not df.hidden
                   and df.fieldtype not in ("Section Break", "Column Break", "Tab Break", "HTML",
                                            "Button", "Table", "Attach", "Attach Image")][:MAX_COLUMNS]
        rows = doc.get(table.fieldname) or []
        lines = {
            "label": _(table.label or table.fieldname),
            "columns": [_(df.label or df.fieldname) for df in columns],
            "rows": [[_fmt(row.get(df.fieldname), df, row) for df in columns] for row in rows[:MAX_ROWS]],
            "total_rows": len(rows),
        }

    attachments = [
        {"file_name": f.file_name or f.file_url, "file_url": f.file_url}
        for f in frappe.get_all(
            "File",
            filters={"attached_to_doctype": doctype, "attached_to_name": docname, "is_folder": 0},
            fields=["file_name", "file_url"],
            order_by="creation asc",
        )
        if f.file_url
    ]

    comments = []
    for c in frappe.get_all(
        "Comment",
        filters={"reference_doctype": doctype, "reference_name": docname,
                 "comment_type": ["in", ["Workflow", "Comment"]]},
        fields=["comment_type", "content", "owner", "creation"],
        order_by="creation desc",
        limit=MAX_COMMENTS,
    ):
        text = strip_html(cstr(c.content)).strip()
        if not text:
            continue
        comments.append({
            "by": frappe.utils.get_fullname(c.owner),
            "on": frappe.utils.format_datetime(c.creation, "dd/MM/yy HH:mm"),
            "text": text[:MAX_NOTE_CHARS],
            "type": c.comment_type,
        })

    return {
        "notes": notes,
        "lines": lines,
        "attachments": attachments,
        "comments": comments,
    }
