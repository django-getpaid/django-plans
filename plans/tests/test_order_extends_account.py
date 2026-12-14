from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils.timezone import localdate

from plans.models import Order, PlanPricing
from plans.signals import order_completed

User = get_user_model()


def extends_unless_flat_named_gift(order):
    return order.flat_name != "Gift"


@override_settings(
    PLANS_ORDER_EXTENDS_ACCOUNT=f"{__name__}.extends_unless_flat_named_gift"
)
class OrderExtendsAccountTests(TestCase):
    fixtures = ["initial_plan", "test_django-plans_auth", "test_django-plans_plans"]

    def setUp(self):
        self.user_plan = User.objects.get(username="test1").userplan
        self.user_plan.expire = localdate() + timedelta(days=10)
        self.user_plan.save()
        self.plan_pricing = PlanPricing.objects.filter(
            plan=self.user_plan.plan, pricing__period__gt=0
        ).first()

    def create_order(self, flat_name):
        return Order.objects.create(
            user=self.user_plan.user,
            plan=self.plan_pricing.plan,
            pricing=self.plan_pricing.pricing,
            amount=100,
            flat_name=flat_name,
        )

    def test_order_that_does_not_extend_completes_without_touching_userplan(self):
        order = self.create_order("Gift")
        received = []

        def receiver(sender, **kwargs):
            received.append(sender)

        order_completed.connect(receiver)
        self.addCleanup(order_completed.disconnect, receiver)

        self.assertTrue(order.complete_order())

        order.refresh_from_db()
        self.assertEqual(order.status, Order.STATUS.COMPLETED)
        self.assertIsNotNone(order.completed)
        self.assertIsNone(order.plan_extended_from)
        self.assertIsNone(order.plan_extended_until)
        self.assertEqual(received, [order])
        self.user_plan.refresh_from_db()
        self.assertEqual(self.user_plan.expire, localdate() + timedelta(days=10))

    def test_returning_order_that_does_not_extend_keeps_userplan(self):
        order = self.create_order("Gift")
        order.complete_order()

        order.return_order()

        self.assertEqual(order.status, Order.STATUS.RETURNED)
        self.user_plan.refresh_from_db()
        self.assertEqual(self.user_plan.expire, localdate() + timedelta(days=10))

    def test_other_orders_still_extend_and_return(self):
        order = self.create_order("")
        order.complete_order()
        self.user_plan.refresh_from_db()
        self.assertEqual(
            self.user_plan.expire,
            localdate() + timedelta(days=10 + self.plan_pricing.pricing.period),
        )

        order.return_order()

        self.user_plan.refresh_from_db()
        self.assertEqual(self.user_plan.expire, localdate() + timedelta(days=10))
