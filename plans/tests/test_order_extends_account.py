from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils.timezone import localdate

from plans.models import Order, PlanPricing, Pricing
from plans.signals import order_completed

User = get_user_model()


def extends_unless_flat_named_gift(order):
    return order.flat_name != "Gift"


def never_extends(order):
    return False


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

    def test_stale_instance_does_not_complete_order_again(self):
        order = self.create_order("")
        stale = Order.objects.get(pk=order.pk)
        order.complete_order()
        stale.flat_name = "Renamed"

        self.assertFalse(stale.complete_order())
        stale.save()

        self.assertEqual(stale.flat_name, "Renamed")
        self.assertFalse(Order.objects.get(pk=order.pk).complete_order())
        order.refresh_from_db()
        self.assertEqual(order.status, Order.STATUS.COMPLETED)
        self.assertEqual(order.flat_name, "Renamed")
        self.user_plan.refresh_from_db()
        self.assertEqual(order.plan_extended_until, self.user_plan.expire)
        self.assertEqual(
            self.user_plan.expire,
            localdate() + timedelta(days=10 + self.plan_pricing.pricing.period),
        )

    def test_stale_instance_refunds_the_persisted_pricing(self):
        order = Order.objects.create(
            user=self.user_plan.user, plan=self.plan_pricing.plan, amount=100
        )
        stale = Order.objects.get(pk=order.pk)
        order.pricing = self.plan_pricing.pricing
        order.save()
        order.complete_order()

        self.assertFalse(stale.complete_order())
        stale.return_order()

        order.refresh_from_db()
        self.assertEqual(order.status, Order.STATUS.RETURNED)
        self.assertEqual(order.pricing, self.plan_pricing.pricing)
        self.user_plan.refresh_from_db()
        self.assertEqual(self.user_plan.expire, localdate() + timedelta(days=10))

    def test_stale_instance_of_reassigned_order_is_not_refunded(self):
        other = User.objects.create(username="other")
        order = self.create_order("")
        order.complete_order()
        stale = Order.objects.get(pk=order.pk)
        order.user = other
        order.save()

        with self.assertRaisesMessage(ValueError, "reassigned"):
            stale.return_order()

        order.refresh_from_db()
        self.assertEqual(order.status, Order.STATUS.COMPLETED)
        self.assertEqual(order.user, other)
        self.user_plan.refresh_from_db()
        self.assertEqual(
            self.user_plan.expire,
            localdate() + timedelta(days=10 + self.plan_pricing.pricing.period),
        )

    def test_duplicate_completion_of_reassigned_order_keeps_the_guard(self):
        other = User.objects.create(username="other")
        other.userplan.expire = localdate() + timedelta(days=10)
        other.userplan.save()
        order = self.create_order("")
        order.complete_order()
        stale = Order.objects.get(pk=order.pk)
        order.user = other
        order.save()

        with self.assertRaisesMessage(ValueError, "reassigned"):
            stale.complete_order()
        with self.assertRaisesMessage(ValueError, "reassigned"):
            stale.return_order()

        order.refresh_from_db()
        self.assertEqual(order.status, Order.STATUS.COMPLETED)
        other.userplan.refresh_from_db()
        self.assertEqual(other.userplan.expire, localdate() + timedelta(days=10))

    def test_stale_instance_refunds_by_the_persisted_classification(self):
        order = self.create_order("")
        stale = Order.objects.get(pk=order.pk)
        order.flat_name = "Gift"
        order.save()
        order.complete_order()
        stale.complete_order()

        stale.return_order()

        order.refresh_from_db()
        self.assertEqual(order.status, Order.STATUS.RETURNED)
        self.assertEqual(order.flat_name, "Gift")
        self.user_plan.refresh_from_db()
        self.assertEqual(self.user_plan.expire, localdate() + timedelta(days=10))

    def test_order_created_with_string_user_id_returns(self):
        order = Order.objects.create(
            user_id=str(self.user_plan.user_id),
            plan=self.plan_pricing.plan,
            pricing=self.plan_pricing.pricing,
            amount=100,
        )
        order.complete_order()

        order.return_order()

        self.assertEqual(order.status, Order.STATUS.RETURNED)

    def test_stale_instance_refunds_by_the_persisted_pricing_period(self):
        order = self.create_order("")
        stale = Order.objects.select_related("pricing").get(pk=order.pk)
        Pricing.objects.filter(pk=order.pricing_id).update(period=35)
        Order.objects.get(pk=order.pk).complete_order()
        stale.complete_order()

        stale.return_order()

        self.assertEqual(stale.status, Order.STATUS.RETURNED)
        self.user_plan.refresh_from_db()
        self.assertEqual(self.user_plan.expire, localdate() + timedelta(days=10))

    def test_stale_instance_return_keeps_the_persisted_amount_and_tax(self):
        order = self.create_order("")
        stale = Order.objects.get(pk=order.pk)
        order.complete_order()
        Order.objects.filter(pk=order.pk).update(amount=200, tax=21)
        stale.complete_order()

        stale.return_order()

        order.refresh_from_db()
        self.assertEqual(order.status, Order.STATUS.RETURNED)
        self.assertEqual((order.amount, order.tax), (200, 21))
        self.user_plan.refresh_from_db()
        self.assertEqual(self.user_plan.expire, localdate() + timedelta(days=10))

    def test_return_reduces_what_completion_extended_after_reclassification(self):
        order = self.create_order("")
        order.complete_order()

        with override_settings(PLANS_ORDER_EXTENDS_ACCOUNT=f"{__name__}.never_extends"):
            order.return_order()

        self.user_plan.refresh_from_db()
        self.assertEqual(self.user_plan.expire, localdate() + timedelta(days=10))

    def test_return_keeps_userplan_for_gift_after_setting_removal(self):
        order = self.create_order("Gift")
        order.complete_order()

        with override_settings(PLANS_ORDER_EXTENDS_ACCOUNT=None):
            with self.assertRaisesMessage(ValueError, "Invalid order state"):
                order.return_order()

        order.refresh_from_db()
        self.assertEqual(order.status, Order.STATUS.COMPLETED)
        self.user_plan.refresh_from_db()
        self.assertEqual(self.user_plan.expire, localdate() + timedelta(days=10))

    def test_order_that_does_not_extend_shows_no_plan_validity(self):
        order = self.create_order("Gift")

        self.assertIsNone(order.get_plan_extended_from())
        self.assertIsNone(order.get_plan_extended_until())

    def test_gift_with_prefilled_window_is_not_reduced_on_refund(self):
        order = self.create_order("Gift")
        order.plan_extended_from = localdate()
        order.plan_extended_until = localdate() + timedelta(
            days=self.plan_pricing.pricing.period
        )
        order.save()
        order.complete_order()

        order.return_order()

        self.user_plan.refresh_from_db()
        self.assertEqual(self.user_plan.expire, localdate() + timedelta(days=10))

    def test_completed_order_shows_the_validity_it_stored(self):
        order = self.create_order("")
        order.complete_order()
        stored = (order.plan_extended_from, order.plan_extended_until)

        with override_settings(PLANS_ORDER_EXTENDS_ACCOUNT=f"{__name__}.never_extends"):
            self.assertEqual(
                (order.get_plan_extended_from(), order.get_plan_extended_until()),
                stored,
            )

    def test_completed_gift_shows_no_validity_after_setting_removal(self):
        order = self.create_order("Gift")
        order.complete_order()

        with override_settings(PLANS_ORDER_EXTENDS_ACCOUNT=None):
            self.assertIsNone(order.get_plan_extended_from())
            self.assertIsNone(order.get_plan_extended_until())

    def test_unpriced_gift_of_user_without_userplan_returns_after_setting_removal(self):
        user = User.objects.create(username="no-userplan")
        user.userplan.delete()
        user = User.objects.get(pk=user.pk)
        order = Order.objects.create(
            user=user,
            plan=self.plan_pricing.plan,
            pricing=None,
            amount=0,
            flat_name="Gift",
        )
        order.complete_order()

        with override_settings(PLANS_ORDER_EXTENDS_ACCOUNT=None):
            order.return_order()

        self.assertEqual(order.status, Order.STATUS.RETURNED)
