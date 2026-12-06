# permission_manager/permission_manager/api/approval_preview.py
"""What an approver decides on, without opening the document.

The inline preview showed at most eight short fields and skipped every text field, every table
and every attachment -- so the remarks, the justification, the lines being bought and the quote
the workflow insists on were exactly what an approver could not see from the page. This sends
what the detail panel draws, read with the caller's own permissions (field-level ones included):

* header   -- who the document is with (supplier, customer, employee ...), its total, and a few
              facts (raised by, dates, branch)
* facts    -- other key fields, label and formatted value
* notes    -- the text the person who raised it wrote
* lines    -- the main table: columns chosen for reading (item, code, qty, rate, amount), numbers
              marked so they align right, the first rows, and how many there are in all
* summary  -- net total, each tax line, discount, grand / rounded total, as on the print
* attachments -- name, link, type and size
* comments -- the latest comments and workflow notes
"""

import frappe
from frappe import _
from frappe.utils import cint, cstr, flt, strip_html

#: Table fields read first when a doctype has several (the lines a person thinks of as "the
#: document"); otherwise the first table that has rows.
_PREFERRED_TABLES = ("items", "accounts", "references", "expenses", "deductions", "time_logs")
_TEXT_TYPES = ("Small Text", "Text", "Long Text", "Text Editor", "Markdown Editor")
_SKIP_TEXT = {"address_display", "shipping_address", "company_address_display",
              "dispatch_address", "billing_address_display", "other_charges_calculation",
              "contact_display", "in_words", "base_in_words", "terms"}
_NUMERIC = ("Currency", "Float", "Int", "Percent")

#: Who the document is with, first field the doctype has wins (label comes from the doctype).
_PARTY_FIELDS = ("supplier_name", "customer_name", "employee_name", "party_name", "supplier",
                 "customer", "employee", "party", "title")
#: The document's total, first non-zero wins.
_TOTAL_FIELDS = ("rounded_total", "grand_total", "total_debit", "paid_amount", "received_amount",
                 "total_amount", "total_claimed_amount", "total_sanctioned_amount", "amount")
#: Small facts shown under the header when the doctype has them.
_META_FIELDS = ("posting_date", "transaction_date", "due_date", "schedule_date", "bill_no",
                "bill_date", "cost_center", "branch", "project", "mode_of_payment", "reference_no")
#: Columns read first for a line table, in this order; numbers last so they line up.
_LINE_COLUMNS = ("item_name", "item_code", "account", "party", "description", "expense_type",
                 "qty", "uom", "rate", "amount", "debit_in_account_currency",
                 "credit_in_account_currency", "allocated_amount", "outstanding_amount")
#: Summary lines, in print order.
_SUMMARY_FIELDS = ("net_total", "discount_amount", "total_taxes_and_charges", "grand_total",
                   "rounding_adjustment", "rounded_total", "total_debit", "total_credit")

MAX_NOTES = 4
MAX_NOTE_CHARS = 600
MAX_ROWS = 10
MAX_COLUMNS = 6
MAX_COMMENTS = 6
MAX_FACTS = 8


def _fmt(value, df=None, doc=None) -> str:
    if value in (None, ""):
        return ""
    try:
        return strip_html(cstr(frappe.format_value(value, df, doc=doc))).strip()
    except Exception:
        return cstr(value)


def _usable(df) -> bool:
    return bool(df) and not df.hidden and not getattr(df, "is_virtual", 0)


def _size_label(size) -> str:
    size = cint(size)
    if not size:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return ("%d %s" % (size, unit)) if unit == "B" else ("%.1f %s" % (size, unit)).replace(".0 ", " ")
        size /= 1024.0
    return ""


def _header(doc, meta) -> dict:
    party_df = next((meta.get_field(f) for f in _PARTY_FIELDS
                     if _usable(meta.get_field(f)) and doc.get(f)), None)
    total_df = next((meta.get_field(f) for f in _TOTAL_FIELDS
                     if _usable(meta.get_field(f)) and flt(doc.get(f))), None)
    facts = [{"label": _("Raised by"), "value": frappe.utils.get_fullname(doc.owner)}]
    used = {party_df.fieldname if party_df else None, total_df.fieldname if total_df else None}
    for f in _META_FIELDS:
        df = meta.get_field(f)
        if _usable(df) and doc.get(f):
            facts.append({"label": _(df.label or f), "value": _fmt(doc.get(f), df, doc)})
            used.add(f)
    return {
        "party_label": _(party_df.label) if party_df else "",
        "party": cstr(doc.get(party_df.fieldname)) if party_df else "",
        "total_label": _(total_df.label) if total_df else "",
        "total": _fmt(doc.get(total_df.fieldname), total_df, doc) if total_df else "",
        "facts": facts,
    }, used


def _facts(doc, meta, used: set) -> list:
    """Other short fields worth a glance: what the form puts first (preview, bold, list view)."""
    skip_types = {"Section Break", "Column Break", "Tab Break", "HTML", "Button", "Table",
                  "Table MultiSelect", "Attach", "Attach Image", "Signature", "Code", "JSON",
                  "Password", "Geolocation", "Barcode", "Image", "Fold", "Heading",
                  # yes/no switches ("Disable Rounded Total") are settings, not what is decided
                  "Check"} | set(_TEXT_TYPES)
    skip_names = {"naming_series", "amended_from", "workflow_state", "status", "letter_head",
                  "company", "currency", "conversion_rate", "plc_conversion_rate", "price_list_currency",
                  "language", "select_print_heading", "is_return", "docstatus", "title", "owner"}
    picked = []
    for df in meta.fields:
        if (df.fieldtype in skip_types or df.fieldname in skip_names or df.fieldname in used
                or not _usable(df) or df.print_hide or doc.get(df.fieldname) in (None, "", 0)
                or df.fieldname.startswith("base_") or "address" in df.fieldname
                # the amount written out only repeats the total
                or "in_words" in df.fieldname):
            continue
        weight = 0 if df.in_preview else 1 if df.bold else 2 if df.in_list_view else 3
        picked.append((weight, df))
    picked.sort(key=lambda p: p[0])
    out = []
    for _w, df in picked[:MAX_FACTS]:
        value = _fmt(doc.get(df.fieldname), df, doc)
        if value:
            out.append({"label": _(df.label or df.fieldname), "value": value})
    return out


def _lines(doc, meta):
    tables = [df for df in meta.get_table_fields() if not df.hidden and doc.get(df.fieldname)
              and df.fieldname not in ("taxes", "payment_schedule", "advances", "pricing_rules",
                                       "packed_items", "sales_team", "payments")]
    table = next((next((df for df in tables if df.fieldname == name), None) for name in _PREFERRED_TABLES
                  if any(df.fieldname == name for df in tables)), None) or (tables[0] if tables else None)
    if not table:
        return None
    child = frappe.get_meta(table.options)
    rows = doc.get(table.fieldname) or []

    def has_values(fieldname):
        return any(r.get(fieldname) not in (None, "", 0) for r in rows)

    columns = []
    for f in _LINE_COLUMNS:
        df = child.get_field(f)
        if _usable(df) and has_values(f) and df.fieldtype not in ("Table", "HTML"):
            # an item's name and code together; its description only when there is no name
            if f == "description" and any(c.fieldname in ("item_name", "account") for c in columns):
                continue
            columns.append(df)
    if len(columns) < 2:
        columns = [df for df in child.fields
                   if cint(df.in_list_view) and _usable(df)
                   and df.fieldtype not in ("Section Break", "Column Break", "Tab Break", "HTML",
                                            "Button", "Table", "Attach", "Attach Image")]
    # text first, numbers after, so the amounts line up on the right
    columns = [c for c in columns if c.fieldtype not in _NUMERIC] + [c for c in columns if c.fieldtype in _NUMERIC]
    columns = columns[:MAX_COLUMNS]
    return {
        "label": _(table.label or table.fieldname),
        "columns": [{"label": _(df.label or df.fieldname), "numeric": df.fieldtype in _NUMERIC}
                    for df in columns],
        "rows": [[_fmt(row.get(df.fieldname), df, row) for df in columns] for row in rows[:MAX_ROWS]],
        "total_rows": len(rows),
    }


def _summary(doc, meta) -> list:
    out = []
    for f in _SUMMARY_FIELDS:
        df = meta.get_field(f)
        if not _usable(df) or not flt(doc.get(f)):
            continue
        if f == "total_taxes_and_charges" and doc.get("taxes"):
            # the tax lines themselves say more than their sum
            for t in doc.get("taxes") or []:
                if flt(t.get("tax_amount")):
                    tdf = frappe.get_meta(t.doctype).get_field("tax_amount")
                    out.append({"label": cstr(t.get("description") or t.get("account_head")),
                                "value": _fmt(t.get("tax_amount"), tdf, t)})
            continue
        if f == "rounded_total" and flt(doc.get("rounded_total")) == flt(doc.get("grand_total")):
            continue
        out.append({"label": _(df.label or f), "value": _fmt(doc.get(f), df, doc),
                    "strong": f in ("grand_total", "rounded_total", "total_debit")})
    return out


@frappe.whitelist()
def get_approval_preview(doctype: str, docname: str) -> dict:
    if not frappe.has_permission(doctype, "read", doc=docname):
        frappe.throw(_("Not permitted to read {0} {1}").format(_(doctype), docname), frappe.PermissionError)

    doc = frappe.get_doc(doctype, docname)
    # fields (and child columns) above the caller's permission level are removed, as the form does
    doc.apply_fieldlevel_read_permissions()
    meta = frappe.get_meta(doctype)

    header, used = _header(doc, meta)

    # notes: remarks, justification, instructions -- whatever text the person who raised it wrote
    notes = []
    for df in meta.fields:
        if df.fieldtype not in _TEXT_TYPES or df.hidden or df.fieldname in _SKIP_TEXT:
            continue
        # addresses are printed blocks, not something the person who raised it wrote; a party
        # name kept in a text field ("Customer Name") is already the header
        if ("address" in df.fieldname or df.fieldname.endswith("_display")
                or "in_words" in df.fieldname or df.fieldname in _PARTY_FIELDS):
            continue
        text = strip_html(cstr(doc.get(df.fieldname))).strip()
        if not text or text == header.get("party"):
            continue
        notes.append({"label": _(df.label or df.fieldname),
                      "text": text[:MAX_NOTE_CHARS] + ("…" if len(text) > MAX_NOTE_CHARS else "")})
        if len(notes) >= MAX_NOTES:
            break

    attachments = []
    for f in frappe.get_all(
        "File",
        filters={"attached_to_doctype": doctype, "attached_to_name": docname, "is_folder": 0},
        fields=["file_name", "file_url", "file_size", "file_type"],
        order_by="creation asc",
    ):
        if not f.file_url:
            continue
        name = f.file_name or f.file_url.rsplit("/", 1)[-1]
        ext = (f.file_type or name.rsplit(".", 1)[-1] if "." in name else f.file_type or "").lower()
        attachments.append({"file_name": name, "file_url": f.file_url, "ext": ext,
                            "size": _size_label(f.file_size)})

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
        "header": header,
        "facts": _facts(doc, meta, used),
        "notes": notes,
        "lines": _lines(doc, meta),
        "summary": _summary(doc, meta),
        "attachments": attachments,
        "comments": comments,
    }
