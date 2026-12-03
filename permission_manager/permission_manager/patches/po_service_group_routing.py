# permission_manager/permission_manager/patches/po_service_group_routing.py
"""A Purchase Order for a service goes to its department, as its invoice does.

The invoice was already routed by the group its expense account carries (Vehicle, Office, Rent, ...);
the order only knew the Asset chain, so a garage order went to the normal PO approver. The order is now
stamped the same way (stamp_purchase_order) and the Purchase Order workflow needs the group chains.

Done in place, never by a rebuild: the chains' states and transitions that are missing are inserted, and
every route at Pending that ignores the group is closed to an order that carries one, so the normal
approver cannot approve around the department. A rebuild would regenerate the whole workflow and undo
the edits another app made to generated rows (Steel Force: sf_trading's finance hand-over).

Idempotent: a present row is not added twice, and a guarded condition is not wrapped again.
"""

import frappe

from permission_manager.permission_manager.api.approval_group import (
	_grant_perms,
	add_po_group_routes,
	guard_po_plain_routes,
)


def execute():
	added = add_po_group_routes()
	guarded = guard_po_plain_routes()
	if added:
		# the roles of the new stages act on the order, so they need its DocType permissions;
		# only the order's: the other workflows are not touched by this patch
		_grant_perms(("Purchase Order",))
	if added or guarded:
		frappe.clear_cache()
		print("po_service_group_routing: %s row(s) added, %s route(s) closed to group orders" % (added, guarded))
