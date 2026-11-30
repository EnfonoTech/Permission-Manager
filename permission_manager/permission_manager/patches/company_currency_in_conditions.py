# permission_manager/permission_manager/patches/company_currency_in_conditions.py
"""A route decided by the document's currency compares it with the document's OWN company's currency.

`doc.currency == 'BHD'` says "local" only for a company that trades in dinars. It was the site's default
company currency baked in as a literal, so a second company in another currency (Steel Force Oman, OMR)
had every document routed as foreign. The generated Purchase Invoice rows were fixed in d52cf1e (one
common workflow, the lookup `frappe.db.get_value('Company', doc.company, 'default_currency')` in the
condition). Rows a site added by hand are not generated, so a rebuild keeps them as they are, and they
still carry the literal: on Steel Force, Purchase Order Approval has six of them (Pending -> Approve /
Reject / Pending Finance, `doc.currency == 'BHD'` and `!= 'BHD'`).

This rewrites such a comparison on any transition: `doc.currency ==/!= '<literal>'` becomes
`doc.currency ==/!= <company currency lookup>`. Only the literal the site's default company has is
touched -- that is the one the old code baked in -- so a route that deliberately names another currency
('USD') stays as written. A condition with no such comparison is not touched.

Idempotent: a rewritten condition has no literal left to match.
"""

import re

import frappe

from permission_manager.permission_manager.api.approval_group import COMPANY_CURRENCY_EXPR

_COMPARE = re.compile(r"""doc\.currency(\s*)(==|!=)(\s*)(['"])([A-Za-z]{3})\4""")


def company_currency_condition(condition, literal):
	"""`condition` with each `doc.currency ==/!= '<literal>'` compared against the document's company currency."""
	if not condition or not literal:
		return condition

	def swap(match):
		if match.group(5).upper() != literal.upper():
			return match.group(0)
		return "doc.currency%s%s%s%s" % (match.group(1), match.group(2), match.group(3), COMPANY_CURRENCY_EXPR)

	return _COMPARE.sub(swap, condition)


def execute():
	company = frappe.db.get_single_value("Global Defaults", "default_company")
	literal = company and frappe.db.get_value("Company", company, "default_currency")
	if not literal:
		return

	rows = frappe.get_all(
		"PM Workflow Transition",
		filters={"condition": ["like", "%currency%"]},
		fields=["name", "parent", "condition"],
	)
	changed = []
	for row in rows:
		new = company_currency_condition(row.condition, literal)
		if new != row.condition:
			frappe.db.set_value("PM Workflow Transition", row.name, "condition", new, update_modified=False)
			changed.append(row.parent)

	if changed:
		# workflows are read from the document cache
		frappe.clear_cache()
		print("company_currency_in_conditions: %s condition(s) in %s" % (len(changed), ", ".join(sorted(set(changed)))))
