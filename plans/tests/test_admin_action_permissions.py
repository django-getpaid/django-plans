from django.contrib.admin import site as admin_site
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import RequestFactory, TestCase
from django.urls import reverse
from model_bakery import baker

from plans.base.models import (
    AbstractInvoice,
    AbstractOrder,
    AbstractPlan,
    AbstractUserPlan,
)

User = get_user_model()
Invoice = AbstractInvoice.get_concrete_model()
Order = AbstractOrder.get_concrete_model()
Plan = AbstractPlan.get_concrete_model()
UserPlan = AbstractUserPlan.get_concrete_model()

ACTIONS = {
    Order: ["make_order_completed", "make_order_returned", "make_order_invoice"],
    Invoice: ["cancel_selected_invoices", "create_partial_credit_note"],
    UserPlan: ["autorenew_payment"],
    Plan: ["copy_plan"],
}


class AdminActionPermissionTests(TestCase):
    fixtures = ["initial_plan", "test_django-plans_auth", "test_django-plans_plans"]

    def _staff(self, *codenames):
        user = baker.make(User, is_staff=True)
        user.user_permissions.set(
            Permission.objects.filter(
                content_type__app_label="plans", codename__in=codenames
            )
        )
        return User.objects.get(pk=user.pk)

    def _actions(self, user, model):
        request = RequestFactory().get("/")
        request.user = user
        return set(admin_site._registry[model].get_actions(request))

    def test_view_permission_offers_no_action(self):
        user = self._staff("view_order", "view_invoice", "view_userplan", "view_plan")

        for model, actions in ACTIONS.items():
            with self.subTest(model=model.__name__):
                self.assertFalse(self._actions(user, model) & set(actions))

    def test_change_permission_offers_the_actions_that_change_the_model(self):
        user = self._staff("change_order", "change_invoice", "change_userplan")

        self.assertEqual(
            self._actions(user, Order),
            {"make_order_completed", "make_order_returned"},
        )
        self.assertEqual(
            self._actions(user, Invoice),
            {"cancel_selected_invoices", "create_partial_credit_note"},
        )
        self.assertEqual(self._actions(user, UserPlan), {"autorenew_payment"})

    def test_invoicing_orders_needs_the_permission_to_add_invoices(self):
        user = self._staff("view_order", "add_invoice")

        self.assertEqual(self._actions(user, Order), {"make_order_invoice"})

    def test_copying_a_plan_needs_the_permission_to_add_plans(self):
        user = self._staff("view_plan", "add_plan")

        self.assertEqual(self._actions(user, Plan), {"copy_plan"})

    def test_view_only_staff_cannot_post_the_action(self):
        order = baker.make(Order, user=baker.make(User), status=Order.STATUS.NEW)
        self.client.force_login(self._staff("view_order"))

        self.client.post(
            reverse("admin:plans_order_changelist"),
            {"action": "make_order_completed", "_selected_action": [order.pk]},
        )

        order.refresh_from_db()
        self.assertEqual(order.status, Order.STATUS.NEW)
