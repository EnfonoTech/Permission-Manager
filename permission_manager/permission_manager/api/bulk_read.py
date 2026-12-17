# permission_manager/permission_manager/api/bulk_read.py
"""Reading the rows that belong to a long list of names, without one enormous query.

Frappe 15.114 parses every query `get_all` / `get_list` builds and refuses one over 10,000 tokens:

    sqlparse.exceptions.SQLParseError: Maximum number of tokens exceeded (10000).

A name in an IN list costs two tokens, so about 5,000 names is the end of it. The approvals page reads
every open action on the site, whoever is looking, so the day a bulk import raised 5,284 requests it
stopped loading for everybody (Steel Force, 17 December 2026). Anything that grows with the number of
documents waiting is read through here.
"""

import frappe

BATCH = 500


def batches(values) -> list:
    """`values` in lists of at most BATCH, each value once and blanks left out."""
    values = list(dict.fromkeys(v for v in (values or []) if v))
    return [values[start:start + BATCH] for start in range(0, len(values), BATCH)]


def get_all_in(doctype: str, values, in_field: str = "name", filters: dict = None, **kwargs) -> list:
    """`frappe.get_all` for the rows whose `in_field` is one of `values`, a batch at a time.

    No values means no rows. An `order_by` holds inside a batch only: rows of one value stay together
    and in order, the list as a whole does not.
    """
    rows = []
    for batch in batches(values):
        rows += frappe.get_all(doctype, filters=dict(filters or {}, **{in_field: ["in", batch]}), **kwargs)
    return rows
