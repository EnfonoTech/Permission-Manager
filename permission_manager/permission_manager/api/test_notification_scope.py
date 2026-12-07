# permission_manager/permission_manager/api/test_notification_scope.py
"""The bell tells only people who could open the document.

What went wrong on a live site (Steel Force, December 2026): the approval workflows are common to
every company and a role is site-wide, so a new approval rang the bell of EVERY holder of the role
(the first 50 the database listed): Bahrain approvers were told about Oman customers and Oman
counter-sale users about Bahrain vouchers, each notification linking to a document their User
Permissions keep them off.

Mock-based on purpose: the rule is about who is told, not about the database, so these run the same
on a bench and on a laptop.
"""

from unittest import SkipTest, TestCase, mock

import frappe
from frappe.model.document import Document

from permission_manager.permission_manager.api import approver_away
from permission_manager.permission_manager.api import notification_scope as scope

DOC = frappe._dict(doctype="Customer", name="OM-CUSTOMER")


class FakeDoc(Document):
    """A real Document subclass without a database behind it."""

    def __init__(self, **values):
        self.__dict__.update(values)

    def get(self, key, default=None):
        return self.__dict__.get(key, default)


def permission(openable, raising=()):
    # frappe.has_permission's real signature (v15): an unknown keyword is a TypeError there, which
    # the code under test would swallow and answer "nobody", so the mock must not accept more
    def has_permission(doctype, ptype="read", doc=None, user=None, throw=False):
        assert throw is False, "a notification check must never raise or log a message"
        if user in raising:
            raise RuntimeError("permission hook failed")
        return user in openable

    return mock.patch.object(frappe, "has_permission", side_effect=has_permission)


class TestUsersWhoMayOpen(TestCase):
    def test_only_users_who_can_read_the_document(self):
        doc = FakeDoc(doctype="Customer", name="OM-CUSTOMER")
        with permission({"om@x.com"}):
            self.assertEqual(scope.users_who_may_open(doc, ["bh@x.com", "om@x.com"]), {"om@x.com"})

    def test_a_user_the_check_fails_for_is_left_out_not_told(self):
        doc = FakeDoc(doctype="Customer", name="OM-CUSTOMER")
        with permission({"a@x.com", "b@x.com"}, raising={"a@x.com"}):
            self.assertEqual(scope.users_who_may_open(doc, ["a@x.com", "b@x.com"]), {"b@x.com"})

    def test_a_loaded_document_is_used_as_it_is(self):
        doc = FakeDoc(doctype="Customer", name="OM-CUSTOMER")
        with permission({"a@x.com"}), mock.patch.object(frappe, "get_doc") as get_doc:
            scope.users_who_may_open(doc, ["a@x.com"])
        get_doc.assert_not_called()

    def test_a_name_only_document_is_loaded_once_for_everyone(self):
        loaded = FakeDoc(doctype="Customer", name="OM-CUSTOMER")
        with permission({"a@x.com", "b@x.com"}), \
             mock.patch.object(frappe, "get_doc", return_value=loaded) as get_doc:
            allowed = scope.users_who_may_open(DOC, ["a@x.com", "b@x.com"])
        self.assertEqual(allowed, {"a@x.com", "b@x.com"})
        get_doc.assert_called_once_with("Customer", "OM-CUSTOMER")

    def test_a_document_that_cannot_be_loaded_reaches_nobody(self):
        with permission({"a@x.com"}), mock.patch.object(frappe, "get_doc", side_effect=Exception("gone")):
            self.assertEqual(scope.users_who_may_open(DOC, ["a@x.com"]), set())

    def test_nobody_to_ask(self):
        with mock.patch.object(frappe, "has_permission") as has_permission:
            self.assertEqual(scope.users_who_may_open(DOC, [None, ""]), set())
        has_permission.assert_not_called()


class TestRoleRecipients(TestCase):
    def holders(self, holders, enabled=None):
        """frappe.get_all as the role query and the enabled-user query see it."""

        def get_all(doctype, filters=None, pluck=None, **kwargs):
            if doctype == "Has Role":
                return list(holders)
            if doctype == "User":
                wanted = set(filters["name"][1])
                return [u for u in holders if u in wanted and (enabled is None or u in enabled)]
            raise AssertionError(doctype)

        return mock.patch.object(frappe, "get_all", side_effect=get_all)

    def test_the_bahrain_holder_is_not_told_about_an_oman_document(self):
        doc = FakeDoc(doctype="Customer", name="OM-CUSTOMER")
        with self.holders(["fathima@x.com", "om.accounts@x.com"]), permission({"om.accounts@x.com"}):
            self.assertEqual(scope.role_recipients("Customer Approver", doc), {"om.accounts@x.com"})

    def test_a_disabled_holder_is_not_told(self):
        doc = FakeDoc(doctype="Customer", name="OM-CUSTOMER")
        with self.holders(["a@x.com", "gone@x.com"], enabled={"a@x.com"}), \
             permission({"a@x.com", "gone@x.com"}):
            self.assertEqual(scope.role_recipients("Customer Approver", doc), {"a@x.com"})

    def test_excluded_users_are_never_asked_about(self):
        doc = FakeDoc(doctype="Customer", name="OM-CUSTOMER")
        with self.holders(["Administrator", "me@x.com", "a@x.com"]), permission({"a@x.com"}) as has_permission:
            got = scope.role_recipients("Customer Approver", doc, exclude=("Administrator", "me@x.com"))
        self.assertEqual(got, {"a@x.com"})
        asked = {c.kwargs["user"] for c in has_permission.call_args_list}
        self.assertEqual(asked, {"a@x.com"})

    def test_the_cap_applies_after_the_filter_not_before(self):
        # 60 people from the other company sort first; the 3 who may open it must still be told
        doc = FakeDoc(doctype="Customer", name="OM-CUSTOMER")
        outsiders = ["a%02d@x.com" % i for i in range(60)]
        insiders = ["z1@x.com", "z2@x.com", "z3@x.com"]
        with self.holders(outsiders + insiders), permission(set(insiders)):
            self.assertEqual(scope.role_recipients("Customer Approver", doc), set(insiders))

    def test_never_more_than_the_cap(self):
        doc = FakeDoc(doctype="Customer", name="OM-CUSTOMER")
        everyone = ["u%03d@x.com" % i for i in range(120)]
        with self.holders(everyone), permission(set(everyone)):
            got = scope.role_recipients("Customer Approver", doc)
        self.assertEqual(len(got), scope.ROLE_NOTIFY_CAP)
        self.assertEqual(got, set(sorted(everyone)[:scope.ROLE_NOTIFY_CAP]))

    def test_a_role_nobody_holds(self):
        with self.holders([]), mock.patch.object(frappe, "has_permission") as has_permission:
            self.assertEqual(scope.role_recipients("Customer Approver", DOC), set())
        has_permission.assert_not_called()


class TestBellUsesTheScope(TestCase):
    """`_push_inbox_notifications` rings only the scoped role holders and the people named."""

    @classmethod
    def setUpClass(cls):
        try:
            from permission_manager.permission_manager.doctype.pm_workflow_action import (
                pm_workflow_action as engine,
            )
        except Exception as error:  # a laptop without the engine's own imports
            raise SkipTest("engine not importable here: %s" % error)
        cls.engine = engine

    def ring(self, assignments, recipients):
        created, realtime = [], []
        logs = mock.MagicMock()
        logs.side_effect = lambda spec: created.append(spec["for_user"]) or mock.MagicMock()

        with mock.patch.object(frappe, "session", frappe._dict(user="niyas@x.com")),              mock.patch.object(approver_away, "role_cover", return_value={}), \
             mock.patch.object(scope, "role_recipients", side_effect=lambda role, doc, exclude=(): set(recipients)) as role, \
             mock.patch("frappe.db.exists", return_value=True), \
             mock.patch.object(frappe, "get_doc", logs), \
             mock.patch.object(frappe, "publish_realtime", side_effect=lambda **kw: realtime.append(kw["user"])):
            self.engine._push_inbox_notifications(assignments, DOC)
        return sorted(created), sorted(realtime), role

    def test_role_broadcast_reaches_only_the_scoped_users(self):
        created, realtime, role = self.ring([("Role", "Customer Approver", None, None)], {"om@x.com"})
        self.assertEqual(created, ["om@x.com"])
        self.assertEqual(realtime, ["om@x.com"])
        role.assert_called_once()
        self.assertEqual(role.call_args.args[0], "Customer Approver")

    def test_a_named_approver_is_told_whatever_the_scope(self):
        created, _, role = self.ring([("User", "fathima@x.com", "fathima@x.com", "niyas@x.com")], set())
        self.assertEqual(created, ["fathima@x.com"])
        role.assert_not_called()

    def test_a_pinned_role_row_is_a_named_approver(self):
        created, _, role = self.ring([("Role", "Stock Manager", "wh@x.com", "niyas@x.com")], {"other@x.com"})
        self.assertEqual(created, ["wh@x.com"])
        role.assert_not_called()

    def test_the_person_who_caused_it_is_not_told(self):
        created, _, _ = self.ring([("User", "niyas@x.com", None, None)], set())
        self.assertEqual(created, [])
