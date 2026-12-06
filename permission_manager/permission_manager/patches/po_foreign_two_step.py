# permission_manager/permission_manager/patches/po_foreign_two_step.py
"""A foreign-currency Purchase Order is approved twice: the buyer's assistant first, then the foreign approver.

Steel Force already told foreign orders from local ones at Pending, with hand-added rows (an assistant route
for foreign orders, the PO approver's for local ones). But the generated PO approver route names no currency,
so the PO approver could approve a foreign order on its own, and the assistant's approval went straight to
Approved. Now the assistant's approval of a foreign order moves it to `Pending Purchase Approver`, where the
foreign approver (Purchase Approver, the role that approves foreign invoices) approves or rejects it; the PO
approver acts on local orders only.

Done in place, never by a rebuild (see apply_po_foreign_two_step). A site is switched on only when it has both
roles and its workflow already has the assistant's foreign route: any other site keeps its single approval.
The foreign approver acts on the order, so it is given the Purchase Order permissions the workflow needs.

Orders already waiting at Pending keep their state; one that is foreign still lists the PO approver among its
open approvers until it is re-routed (the engine reads the conditions live, so the PO approver has no buttons).

Idempotent: a present row is not added twice and a closed condition is not wrapped again.
"""

import frappe

from permission_manager.permission_manager.api.approval_group import (
	PO_WORKFLOW,
	_common_workflow,
	_grant_perms,
	apply_po_foreign_two_step,
	po_foreign_roles,
	po_has_foreign_route,
)


def execute():
	wf = _common_workflow("Purchase Order", PO_WORKFLOW)
	if not wf or not po_foreign_roles() or not po_has_foreign_route(wf):
		return
	changed = apply_po_foreign_two_step(enable=True)
	if changed:
		_grant_perms(("Purchase Order",))
		frappe.clear_cache()
		print("po_foreign_two_step: %s row(s) changed or added" % changed)
