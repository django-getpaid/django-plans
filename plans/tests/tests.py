import random
import re
import warnings
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock
from unittest.mock import patch

import requests
from django.conf import settings
from django.contrib.admin import site as admin_site
from django.contrib.auth import get_user_model
from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.middleware import SessionMiddleware
from django.core import mail
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.management import call_command
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.test import RequestFactory, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils.timezone import localdate, now
from django_concurrent_tests.helpers import call_concurrently
from freezegun import freeze_time
from internet_sabotage import no_connection
from model_bakery import baker

from plans import tasks
from plans.admin import OrderAdmin, make_order_invoice
from plans.base.models import (
    AbstractBillingInfo,
    AbstractInvoice,
    AbstractOrder,
    AbstractPlan,
    AbstractPlanPricing,
    AbstractPricing,
    AbstractRecurringUserPlan,
    AbstractUserPlan,
)
from plans.plan_change import PlanChangePolicy, StandardPlanChangePolicy
from plans.quota import get_user_quota
from plans.taxation.eu import EUTaxationPolicy
from plans.validators import ModelCountValidator
from plans.views import CreateOrderView

User = get_user_model()
BillingInfo = AbstractBillingInfo.get_concrete_model()
PlanPricing = AbstractPlanPricing.get_concrete_model()
Invoice = AbstractInvoice.get_concrete_model()
Order = AbstractOrder.get_concrete_model()
Plan = AbstractPlan.get_concrete_model()
UserPlan = AbstractUserPlan.get_concrete_model()
Pricing = AbstractPricing.get_concrete_model()


class PlansTestCase(TestCase):
    fixtures = ["initial_plan", "test_django-plans_auth", "test_django-plans_plans"]

    def setUp(self):
        mail.outbox = []

    def test_create_userplans_command(self):
        """Test that create_userplans command creates userplan for users that doesn't have it"""
        u = User.objects.get(username="test1")
        UserPlan.objects.all().delete()
        with self.assertRaises(UserPlan.DoesNotExist):
            u.userplan
        u.refresh_from_db()
        out = StringIO()
        call_command("create_userplans", stdout=out)
        self.assertIn("2 user plans was created", out.getvalue())
        default_plan = Plan.objects.get(pk=1)
        self.assertEqual(u.userplan.plan, default_plan)

    def test_create_userplans(self):
        """Test that create_for_users_without_plan method"""
        u = User.objects.get(username="test1")
        UserPlan.objects.all().delete()
        with self.assertRaises(UserPlan.DoesNotExist):
            u.userplan
        u.refresh_from_db()
        created_plans = UserPlan.create_for_users_without_plan()
        self.assertEqual(created_plans.count(), 2)
        default_plan = Plan.objects.get(pk=1)
        self.assertEqual(u.userplan.plan, default_plan)

    def test_get_user_quota(self):
        u = User.objects.get(username="test1")
        self.assertEqual(
            get_user_quota(u),
            {
                "CUSTOM_WATERMARK": 1,
                "MAX_GALLERIES_COUNT": 3,
                "MAX_PHOTOS_PER_GALLERY": None,
            },
        )

    def test_get_user_quota_expired_no_default(self):
        u = User.objects.get(username="test1")
        u.userplan.expire = localdate() - timedelta(days=5)
        Plan.get_default_plan().delete()
        with self.assertRaises(ValidationError):
            get_user_quota(u)

    def test_get_user_quota_expired_free_plan(self):
        u = User.objects.get(username="test1")
        u.userplan.expire = localdate() - timedelta(days=5)
        with self.assertRaises(ValidationError):
            get_user_quota(u)

    def test_get_plan_quota(self):
        u = User.objects.get(username="test1")
        p = u.userplan.plan
        self.assertEqual(
            p.get_quota_dict(),
            {
                "CUSTOM_WATERMARK": 1,
                "MAX_GALLERIES_COUNT": 3,
                "MAX_PHOTOS_PER_GALLERY": None,
            },
        )

    def test_extend_account_same_plan_future(self):
        u = User.objects.get(username="test1")
        u.userplan.expire = localdate() + timedelta(days=50)
        u.userplan.active = False
        u.userplan.save()
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)
        u.userplan.extend_account(plan_pricing.plan, plan_pricing.pricing)
        self.assertEqual(
            u.userplan.expire,
            localdate()
            + timedelta(days=50)
            + timedelta(days=plan_pricing.pricing.period),
        )
        self.assertEqual(u.userplan.plan, plan_pricing.plan)
        self.assertEqual(u.userplan.active, True)
        self.assertEqual(len(mail.outbox), 1)

    def test_extend_account_same_plan_before(self):
        u = User.objects.get(username="test1")
        u.userplan.expire = localdate() - timedelta(days=50)
        u.userplan.active = False
        u.userplan.save()
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)
        u.userplan.extend_account(plan_pricing.plan, plan_pricing.pricing)
        self.assertEqual(
            u.userplan.expire,
            localdate() + timedelta(days=plan_pricing.pricing.period),
        )
        self.assertEqual(u.userplan.plan, plan_pricing.plan)
        self.assertEqual(u.userplan.active, True)
        self.assertEqual(len(mail.outbox), 1)

    def test_extend_account_other(self):
        """
        Tests extending expired account with other Plan that user had before:
        Tests if expire date is set correctly
        Tests if mail has been send
        Tests if account has been activated
        """
        u = User.objects.get(username="test1")
        u.userplan.expire = localdate() - timedelta(days=50)
        u.userplan.active = False
        u.userplan.save()
        plan_pricing = PlanPricing.objects.filter(
            ~Q(plan=u.userplan.plan) & Q(pricing__period=30)
        )[0]
        u.userplan.extend_account(plan_pricing.plan, plan_pricing.pricing)
        self.assertEqual(
            u.userplan.expire,
            localdate() + timedelta(days=plan_pricing.pricing.period),
        )
        self.assertEqual(u.userplan.plan, plan_pricing.plan)
        self.assertEqual(u.userplan.active, True)
        self.assertEqual(len(mail.outbox), 1)

    # Noon, not midnight: midnight UTC is still the previous day in the
    # test time zone (America/Chicago), and business dates read the local day.
    @freeze_time("2012-01-14 12:00:00")
    def test_extend_account_other_expire_none(self):
        """
        Tests extending expired=None account with other Plan that user had before and is expired:
        Tests if expire stays None
        Tests if mail has been send
        Tests if account stays activated
        """
        u = User.objects.get(username="test1")
        u.userplan.expire = None
        u.userplan.active = False
        u.userplan.save()
        plan_pricing = PlanPricing.objects.filter(
            ~Q(plan=u.userplan.plan) & Q(pricing__period=30)
        )[0]
        default_plan = Plan.objects.get(pk=1)
        u.userplan.extend_account(plan_pricing.plan, plan_pricing.pricing)
        self.assertEqual(u.userplan.expire, date(2012, 2, 13))
        self.assertEqual(u.userplan.plan, default_plan)
        self.assertEqual(u.userplan.active, True)
        self.assertEqual(len(mail.outbox), 1)

    def test_extend_account_other_expire_future(self):
        """
        Tests extending active account with other Plan that user had before:
        Tests if expire date stays the same
        Tests if mail has not been send
        Tests if account has not been activated
        """
        u = User.objects.get(username="test1")
        u.userplan.expire = localdate() + timedelta(days=5)
        u.userplan.active = False
        u.userplan.save()
        plan_pricing = PlanPricing.objects.filter(
            ~Q(plan=u.userplan.plan) & Q(pricing__period=30)
        )[0]
        default_plan = Plan.objects.get(pk=1)
        u.userplan.extend_account(plan_pricing.plan, plan_pricing.pricing)
        self.assertEqual(u.userplan.expire, localdate() + timedelta(days=5))
        self.assertEqual(u.userplan.plan, default_plan)
        self.assertEqual(u.userplan.active, False)
        self.assertEqual(len(mail.outbox), 0)

    def test_reduce_account_future(self):
        u = User.objects.get(username="test1")
        u.userplan.expire = localdate() + timedelta(days=50)
        u.save()
        pricing = Pricing.objects.get(planpricing__plan=u.userplan.plan, period=30)
        u.userplan.reduce_account(pricing)
        self.assertEqual(u.userplan.expire, localdate() + timedelta(days=20))

    def test_reduce_account_before(self):
        u = User.objects.get(username="test1")
        u.userplan.expire = localdate() - timedelta(days=50)
        u.save()
        pricing = Pricing.objects.get(planpricing__plan=u.userplan.plan, period=30)
        u.userplan.reduce_account(pricing)
        self.assertEqual(u.userplan.expire, localdate() - timedelta(days=80))

    def test_reduce_account_expire_none(self):
        u = User.objects.get(username="test1")
        u.userplan.expire = None
        u.save()
        pricing = Pricing.objects.get(planpricing__plan=u.userplan.plan, period=30)
        u.userplan.reduce_account(pricing)
        self.assertIsNone(u.userplan.expire)

    def test_reduce_account_pricing_none(self):
        u = User.objects.get(username="test1")
        u.userplan.expire = localdate() + timedelta(days=50)
        u.save()
        u.userplan.reduce_account(None)
        self.assertEqual(u.userplan.expire, localdate() + timedelta(days=50))

    def test_expire_account(self):
        u = User.objects.get(username="test1")
        u.userplan.expire = localdate() + timedelta(days=50)
        u.userplan.active = True
        u.userplan.save()
        u.userplan.expire_account()
        self.assertEqual(u.userplan.active, False)
        self.assertEqual(len(mail.outbox), 1)

    def test_remind_expire(self):
        u = User.objects.get(username="test1")
        u.userplan.expire = localdate() + timedelta(days=14)
        u.userplan.active = True
        u.userplan.save()
        u.userplan.remind_expire_soon()
        self.assertEqual(u.userplan.active, True)
        self.assertEqual(len(mail.outbox), 1)

    def test_disable_emails(self):
        with self.settings(SEND_PLANS_EMAILS=False):
            # Re-run the remind_expire test, but look for 0 emails sent
            u = User.objects.get(username="test1")
            u.userplan.expire = localdate() + timedelta(days=14)
            u.userplan.active = True
            u.userplan.save()
            u.userplan.remind_expire_soon()
            self.assertEqual(u.userplan.active, True)
            self.assertEqual(len(mail.outbox), 0)

    def test_switch_to_free_no_expiry(self):
        """
        Tests switching to a free Plan and checks that their expiry is cleared
        Tests if expire date is set correctly
        Tests if mail has been send
        Tests if account has been activated
        """
        u = User.objects.get(username="test1")
        u.userplan.expire = localdate() + timedelta(days=14)
        self.assertIsNotNone(u.userplan.expire)

        plan = Plan.objects.get(name="Free")
        self.assertTrue(plan.is_free())
        self.assertNotEqual(u.userplan.plan, plan)

        # Switch to Free Plan
        u.userplan.extend_account(plan, None)
        self.assertEqual(u.userplan.plan, plan)
        self.assertIsNone(u.userplan.expire)
        self.assertEqual(u.userplan.active, True)

    def test_switch_from_free_set_expiry(self):
        """
        Tests switching from a free Plan and should set the expiry date
        Tests if expire date is set correctly
        Tests if mail has been send
        Tests if account has been activated
        """
        u = User.objects.get(username="test1")
        u.userplan.expire = None
        u.userplan.plan = Plan.objects.get(name="Free")
        u.userplan.save()
        self.assertIsNone(u.userplan.expire)
        self.assertTrue(u.userplan.plan.is_free())

        plan = Plan.objects.get(name="Standard")
        self.assertFalse(plan.is_free())
        self.assertNotEqual(u.userplan.plan, plan)
        plan_pricing = PlanPricing.objects.filter(Q(plan=plan) & Q(pricing__period=30))[
            0
        ]

        # Switch to Standard Plan
        u.userplan.extend_account(plan, plan_pricing.pricing)
        self.assertEqual(u.userplan.plan, plan)
        self.assertIsNotNone(u.userplan.expire)
        self.assertEqual(u.userplan.active, True)


class TestInvoice(TestCase):
    fixtures = ["initial_plan", "test_django-plans_auth", "test_django-plans_plans"]

    def test_get_full_number(self):
        i = Invoice()
        i.number = 123
        i.issued = date(2010, 5, 30)
        self.assertEqual(i.get_full_number(), "123/FV/05/2010")

    def test_get_full_number_type1(self):
        i = Invoice()
        i.type = Invoice.INVOICE_TYPES.INVOICE
        i.number = 123
        i.issued = date(2010, 5, 30)
        self.assertEqual(i.get_full_number(), "123/FV/05/2010")

    def test_get_full_number_type2(self):
        i = Invoice()
        i.type = Invoice.INVOICE_TYPES.DUPLICATE
        i.number = 123
        i.issued = date(2010, 5, 30)
        self.assertEqual(i.get_full_number(), "123/FV/05/2010")

    def test_get_full_number_type3(self):
        i = Invoice()
        i.type = Invoice.INVOICE_TYPES.PROFORMA
        i.number = 123
        i.issued = date(2010, 5, 30)
        self.assertEqual(i.get_full_number(), "123/PF/05/2010")

    def test_get_full_number_with_settings(self):
        settings.PLANS_INVOICE_NUMBER_FORMAT = (
            "{{ invoice.issued|date:'Y' }}."
            "{{ invoice.number }}.{{ invoice.issued|date:'m' }}"
        )
        i = Invoice()
        i.number = 123
        i.issued = date(2010, 5, 30)
        self.assertEqual(i.get_full_number(), "2010.123.05")

    def test_set_issuer_invoice_data_raise(self):
        issdata = settings.PLANS_INVOICE_ISSUER
        del settings.PLANS_INVOICE_ISSUER
        i = Invoice()
        self.assertRaises(ImproperlyConfigured, i.set_issuer_invoice_data)
        settings.PLANS_INVOICE_ISSUER = issdata

    def test_set_issuer_invoice_data(self):
        i = Invoice()
        i.set_issuer_invoice_data()
        self.assertEqual(i.issuer_name, settings.PLANS_INVOICE_ISSUER["issuer_name"])
        self.assertEqual(
            i.issuer_street, settings.PLANS_INVOICE_ISSUER["issuer_street"]
        )
        self.assertEqual(
            i.issuer_zipcode, settings.PLANS_INVOICE_ISSUER["issuer_zipcode"]
        )
        self.assertEqual(i.issuer_city, settings.PLANS_INVOICE_ISSUER["issuer_city"])
        self.assertEqual(
            i.issuer_country, settings.PLANS_INVOICE_ISSUER["issuer_country"]
        )
        self.assertEqual(
            i.issuer_tax_number, settings.PLANS_INVOICE_ISSUER["issuer_tax_number"]
        )

    def set_buyer_invoice_data(self):
        i = Invoice()
        u = User.objects.get(username="test1")
        i.set_buyer_invoice_data(u.billinginfo)
        self.assertEqual(i.buyer_name, u.billinginfo.name)
        self.assertEqual(i.buyer_street, u.billinginfo.street)
        self.assertEqual(i.buyer_zipcode, u.billinginfo.zipcode)
        self.assertEqual(i.buyer_city, u.billinginfo.city)
        self.assertEqual(i.buyer_country, u.billinginfo.country)
        self.assertEqual(i.buyer_tax_number, u.billinginfo.tax_number)
        self.assertEqual(i.buyer_name, u.billinginfo.shipping_name)
        self.assertEqual(i.buyer_street, u.billinginfo.shipping_street)
        self.assertEqual(i.buyer_zipcode, u.billinginfo.shipping_zipcode)
        self.assertEqual(i.buyer_city, u.billinginfo.shipping_city)
        self.assertEqual(i.buyer_country, u.billinginfo.shipping_country)

    def test_invoice_number(self):
        settings.PLANS_INVOICE_NUMBER_FORMAT = (
            "{{ invoice.number }}/{% if "
            "invoice.type == invoice.INVOICE_TYPES.PROFORMA %}PF{% else %}FV"
            "{% endif %}/{{ invoice.issued|date:'m/Y' }}"
        )
        o = Order.objects.all()[0]
        day = date(2010, 5, 3)
        i = Invoice(issued=day, selling_date=day, payment_date=day)
        i.copy_from_order(o)
        i.set_issuer_invoice_data()
        i.set_buyer_invoice_data(o.user.billinginfo)
        i.clean()
        i.save()

        self.assertEqual(i.number, 1)
        self.assertEqual(i.full_number, "1/FV/05/2010")

    def test_invoice_number_daily(self):
        settings.PLANS_INVOICE_NUMBER_FORMAT = (
            "{{ invoice.number }}/{% if "
            "invoice.type == invoice.INVOICE_TYPES.PROFORMA %}PF{% else %}FV"
            "{% endif %}/{{ invoice.issued|date:'d/m/Y' }}"
        )
        settings.PLANS_INVOICE_COUNTER_RESET = Invoice.NUMBERING.DAILY

        user = User.objects.get(username="test1")
        plan_pricing = PlanPricing.objects.all()[0]
        tax = getattr(settings, "PLANS_TAX")
        currency = getattr(settings, "PLANS_CURRENCY")
        o1 = Order(
            user=user,
            plan=plan_pricing.plan,
            pricing=plan_pricing.pricing,
            amount=plan_pricing.price,
            tax=tax,
            currency=currency,
        )
        o1.save()

        o2 = Order(
            user=user,
            plan=plan_pricing.plan,
            pricing=plan_pricing.pricing,
            amount=plan_pricing.price,
            tax=tax,
            currency=currency,
        )
        o2.save()

        o3 = Order(
            user=user,
            plan=plan_pricing.plan,
            pricing=plan_pricing.pricing,
            amount=plan_pricing.price,
            tax=tax,
            currency=currency,
        )
        o3.save()

        day = date(2001, 5, 3)
        i1 = Invoice(issued=day, selling_date=day, payment_date=day)
        i1.copy_from_order(o1)
        i1.set_issuer_invoice_data()
        i1.set_buyer_invoice_data(o1.user.billinginfo)
        i1.clean()
        i1.save()

        i2 = Invoice(issued=day, selling_date=day, payment_date=day)
        i2.copy_from_order(o2)
        i2.set_issuer_invoice_data()
        i2.set_buyer_invoice_data(o2.user.billinginfo)
        i2.clean()
        i2.save()

        day = date(2001, 5, 4)
        i3 = Invoice(issued=day, selling_date=day, payment_date=day)
        i3.copy_from_order(o1)
        i3.set_issuer_invoice_data()
        i3.set_buyer_invoice_data(o1.user.billinginfo)
        i3.clean()
        i3.save()

        self.assertEqual(i1.full_number, "1/FV/03/05/2001")
        self.assertEqual(i2.full_number, "2/FV/03/05/2001")
        self.assertEqual(i3.full_number, "1/FV/04/05/2001")

    def test_invoice_number_monthly(self):
        settings.PLANS_INVOICE_NUMBER_FORMAT = (
            "{{ invoice.number }}/{% if "
            "invoice.type == invoice.INVOICE_TYPES.PROFORMA %}PF{% else %}FV"
            "{% endif %}/{{ invoice.issued|date:'m/Y' }}"
        )
        settings.PLANS_INVOICE_COUNTER_RESET = Invoice.NUMBERING.MONTHLY

        user = User.objects.get(username="test1")
        plan_pricing = PlanPricing.objects.all()[0]
        tax = getattr(settings, "PLANS_TAX")
        currency = getattr(settings, "PLANS_CURRENCY")
        o1 = Order(
            user=user,
            plan=plan_pricing.plan,
            pricing=plan_pricing.pricing,
            amount=plan_pricing.price,
            tax=tax,
            currency=currency,
        )
        o1.save()

        o2 = Order(
            user=user,
            plan=plan_pricing.plan,
            pricing=plan_pricing.pricing,
            amount=plan_pricing.price,
            tax=tax,
            currency=currency,
        )
        o2.save()

        o3 = Order(
            user=user,
            plan=plan_pricing.plan,
            pricing=plan_pricing.pricing,
            amount=plan_pricing.price,
            tax=tax,
            currency=currency,
        )
        o3.save()

        day = date(2002, 5, 3)
        i1 = Invoice(issued=day, selling_date=day, payment_date=day)
        i1.copy_from_order(o1)
        i1.set_issuer_invoice_data()
        i1.set_buyer_invoice_data(o1.user.billinginfo)
        i1.clean()
        i1.save()

        day = date(2002, 5, 13)
        i2 = Invoice(issued=day, selling_date=day, payment_date=day)
        i2.copy_from_order(o2)
        i2.set_issuer_invoice_data()
        i2.set_buyer_invoice_data(o2.user.billinginfo)
        i2.clean()
        i2.save()

        day = date(2002, 6, 1)
        i3 = Invoice(issued=day, selling_date=day, payment_date=day)
        i3.copy_from_order(o1)
        i3.set_issuer_invoice_data()
        i3.set_buyer_invoice_data(o1.user.billinginfo)
        i3.clean()
        i3.save()

        self.assertEqual(i1.full_number, "1/FV/05/2002")
        self.assertEqual(i2.full_number, "2/FV/05/2002")
        self.assertEqual(i3.full_number, "1/FV/06/2002")

    def test_invoice_number_annually(self):
        settings.PLANS_INVOICE_NUMBER_FORMAT = (
            "{{ invoice.number }}/{% if "
            "invoice.type == invoice.INVOICE_TYPES.PROFORMA %}PF{% else %}FV"
            "{% endif %}/{{ invoice.issued|date:'Y' }}"
        )
        settings.PLANS_INVOICE_COUNTER_RESET = Invoice.NUMBERING.ANNUALLY

        user = User.objects.get(username="test1")
        plan_pricing = PlanPricing.objects.all()[0]
        tax = getattr(settings, "PLANS_TAX")
        currency = getattr(settings, "PLANS_CURRENCY")
        o1 = Order(
            user=user,
            plan=plan_pricing.plan,
            pricing=plan_pricing.pricing,
            amount=plan_pricing.price,
            tax=tax,
            currency=currency,
        )
        o1.save()

        o2 = Order(
            user=user,
            plan=plan_pricing.plan,
            pricing=plan_pricing.pricing,
            amount=plan_pricing.price,
            tax=tax,
            currency=currency,
        )
        o2.save()

        o3 = Order(
            user=user,
            plan=plan_pricing.plan,
            pricing=plan_pricing.pricing,
            amount=plan_pricing.price,
            tax=tax,
            currency=currency,
        )
        o3.save()

        day = date(1991, 5, 3)
        i1 = Invoice(issued=day, selling_date=day, payment_date=day)
        i1.copy_from_order(o1)
        i1.set_issuer_invoice_data()
        i1.set_buyer_invoice_data(o1.user.billinginfo)
        i1.clean()
        i1.save()

        day = date(1991, 7, 13)
        i2 = Invoice(issued=day, selling_date=day, payment_date=day)
        i2.copy_from_order(o2)
        i2.set_issuer_invoice_data()
        i2.set_buyer_invoice_data(o2.user.billinginfo)
        i2.clean()
        i2.save()

        day = date(1992, 6, 1)
        i3 = Invoice(issued=day, selling_date=day, payment_date=day)
        i3.copy_from_order(o1)
        i3.set_issuer_invoice_data()
        i3.set_buyer_invoice_data(o1.user.billinginfo)
        i3.clean()
        i3.save()

        self.assertEqual(i1.full_number, "1/FV/1991")
        self.assertEqual(i2.full_number, "2/FV/1991")
        self.assertEqual(i3.full_number, "1/FV/1992")

    def test_invoice_number_custom(self):
        settings.PLANS_INVOICE_NUMBER_FORMAT = (
            "{{ invoice.number }}/{% if "
            "invoice.type == invoice.INVOICE_TYPES.PROFORMA %}PF{% else %}FV"
            "{% endif %}/{{ invoice.issued|date:'Y' }}"
        )

        def plans_invoice_counter_reset_function(invoice):
            from plans.base.models import get_initial_number

            older_invoices = Invoice.objects.filter(
                type=invoice.type,
                issued__year=invoice.issued.year,
                issued__month=invoice.issued.month,
                currency=invoice.currency,
            )
            sequence_name = (
                f"{invoice.issued.year}_{invoice.issued.month}_{invoice.currency}"
            )
            return sequence_name, get_initial_number(older_invoices)

        settings.PLANS_INVOICE_COUNTER_RESET = plans_invoice_counter_reset_function

        user = User.objects.get(username="test1")
        plan_pricing = PlanPricing.objects.all()[0]
        tax = getattr(settings, "PLANS_TAX")
        currency = getattr(settings, "PLANS_CURRENCY")
        currency1 = "CZK"
        o1 = Order(
            user=user,
            plan=plan_pricing.plan,
            pricing=plan_pricing.pricing,
            amount=plan_pricing.price,
            tax=tax,
            currency=currency,
        )
        o1.save()

        o2 = Order(
            user=user,
            plan=plan_pricing.plan,
            pricing=plan_pricing.pricing,
            amount=plan_pricing.price,
            tax=tax,
            currency=currency1,
        )
        o2.save()

        o3 = Order(
            user=user,
            plan=plan_pricing.plan,
            pricing=plan_pricing.pricing,
            amount=plan_pricing.price,
            tax=tax,
            currency=currency,
        )
        o3.save()

        day = date(1991, 7, 13)
        i1 = Invoice(issued=day, selling_date=day, payment_date=day)
        i1.copy_from_order(o1)
        i1.set_issuer_invoice_data()
        i1.set_buyer_invoice_data(o1.user.billinginfo)
        i1.clean()
        i1.save()

        day = date(1991, 7, 13)
        i2 = Invoice(issued=day, selling_date=day, payment_date=day)
        i2.copy_from_order(o2)
        i2.set_issuer_invoice_data()
        i2.set_buyer_invoice_data(o2.user.billinginfo)
        i2.clean()
        i2.save()

        day = date(1991, 7, 13)
        i3 = Invoice(issued=day, selling_date=day, payment_date=day)
        i3.copy_from_order(o1)
        i3.set_issuer_invoice_data()
        i3.set_buyer_invoice_data(o1.user.billinginfo)
        i3.clean()
        i3.save()

        self.assertEqual(i1.full_number, "1/FV/1991")
        self.assertEqual(i2.full_number, "1/FV/1991")
        self.assertEqual(i3.full_number, "2/FV/1991")

    def test_set_order(self):
        o = Order.objects.all()[0]

        i = Invoice()
        i.copy_from_order(o)

        self.assertEqual(i.order, o)
        self.assertEqual(i.user, o.user)
        self.assertEqual(i.total_net, o.amount)
        self.assertEqual(i.unit_price_net, o.amount)
        self.assertEqual(i.total, o.total())
        self.assertEqual(i.tax, o.tax)
        self.assertEqual(i.tax_total, o.total() - o.amount)
        self.assertEqual(i.currency, o.currency)

    def test_cancel_invoice_uses_original_payment_date(self):
        """Test that credit notes use the original invoice's payment_date"""
        user = User.objects.get(username="test1")

        # Create billing info for the user (required for Invoice.create)
        BillingInfo.objects.get_or_create(user=user, defaults={"country": "US"})

        plan_pricing = PlanPricing.objects.all()[0]

        # Create an order and invoice with a specific payment date
        original_payment_date = date(2024, 1, 15)
        order = Order(
            user=user,
            plan=plan_pricing.plan,
            pricing=plan_pricing.pricing,
            amount=plan_pricing.price,
            completed=datetime(2024, 1, 15),  # Use datetime to avoid timezone warning
        )
        order.save()

        # Create invoice
        invoice = Invoice.create(order, Invoice.INVOICE_TYPES.INVOICE)
        self.assertIsNotNone(invoice)
        self.assertEqual(invoice.payment_date, original_payment_date)

        # Cancel the invoice (create credit note) on a different date
        with freeze_time("2024-02-20 12:00:00"):
            credit_note = invoice.cancel_invoice(reason="Test cancellation")

        # Credit note should use original invoice's payment_date, not today's date
        self.assertEqual(credit_note.type, Invoice.INVOICE_TYPES.CREDIT_NOTE)
        self.assertEqual(credit_note.payment_date, original_payment_date)
        self.assertNotEqual(credit_note.payment_date, date(2024, 2, 20))
        self.assertEqual(credit_note.issued, date(2024, 2, 20))  # issued is today
        self.assertEqual(credit_note.credit_note_for, invoice)

        # Verify amounts are negated
        self.assertEqual(credit_note.total, -invoice.total)
        self.assertEqual(credit_note.total_net, -invoice.total_net)

    def test_create_partial_credit_note_uses_original_payment_date(self):
        """Test that partial credit notes use the original invoice's payment_date"""
        user = User.objects.get(username="test1")

        # Create billing info for the user (required for Invoice.create)
        BillingInfo.objects.get_or_create(user=user, defaults={"country": "US"})

        plan_pricing = PlanPricing.objects.all()[0]

        # Create an order and invoice with a specific payment date
        original_payment_date = date(2024, 1, 15)
        order = Order(
            user=user,
            plan=plan_pricing.plan,
            pricing=plan_pricing.pricing,
            amount=Decimal("100.00"),
            completed=datetime(2024, 1, 15),  # Use datetime to avoid timezone warning
        )
        order.save()

        # Create invoice
        invoice = Invoice.create(order, Invoice.INVOICE_TYPES.INVOICE)
        self.assertIsNotNone(invoice)
        self.assertEqual(invoice.payment_date, original_payment_date)

        # Create partial credit note on a different date
        with freeze_time("2024-03-10 12:00:00"):
            credit_note = invoice.create_partial_credit_note(
                net_amount=Decimal("30.00"),
                tax_amount=Decimal("6.00"),
                reason="Partial refund",
            )

        # Credit note should use original invoice's payment_date, not today's date
        self.assertEqual(credit_note.type, Invoice.INVOICE_TYPES.CREDIT_NOTE)
        self.assertEqual(credit_note.payment_date, original_payment_date)
        self.assertNotEqual(credit_note.payment_date, date(2024, 3, 10))
        self.assertEqual(credit_note.issued, date(2024, 3, 10))  # issued is today
        self.assertEqual(credit_note.credit_note_for, invoice)

        # Verify amounts
        self.assertEqual(credit_note.total_net, Decimal("-30.00"))
        self.assertEqual(credit_note.tax_total, Decimal("-6.00"))
        self.assertEqual(credit_note.total, Decimal("-36.00"))

    def test_cancel_invoice_with_nullable_fields(self):
        """Test that cancel_invoice handles None values for unit_price_net,
        item_description, and rebate without crashing.

        This covers the case where a subclass (e.g. one using line items)
        sets these fields to None at the class level. The credit note save
        is mocked because the test DB has NOT NULL on these columns, but real
        subclasses remove the columns entirely.
        """
        user = User.objects.get(username="test1")
        BillingInfo.objects.get_or_create(user=user, defaults={"country": "US"})
        plan_pricing = PlanPricing.objects.all()[0]

        order = Order(
            user=user,
            plan=plan_pricing.plan,
            pricing=plan_pricing.pricing,
            amount=plan_pricing.price,
            completed=datetime(2024, 1, 15),
        )
        order.save()

        invoice = Invoice.create(order, Invoice.INVOICE_TYPES.INVOICE)
        self.assertIsNotNone(invoice)

        invoice.__dict__["unit_price_net"] = None
        invoice.__dict__["item_description"] = None
        invoice.__dict__["rebate"] = None

        # Mock save to avoid NOT NULL DB constraint (real subclasses don't have the column)
        with mock.patch.object(Invoice, "save"):
            credit_note = invoice.cancel_invoice(reason="Test with nullable fields")

        self.assertEqual(credit_note.type, Invoice.INVOICE_TYPES.CREDIT_NOTE)
        self.assertEqual(credit_note.credit_note_for, invoice)
        self.assertEqual(credit_note.total, -invoice.total)
        self.assertEqual(credit_note.total_net, -invoice.total_net)
        # Negated unit_price_net should not have been set (it was None)
        self.assertIsNone(credit_note.unit_price_net)

    def test_create_partial_credit_note_with_nullable_fields(self):
        """Test that create_partial_credit_note handles None values for
        unit_price_net, item_description, and rebate without crashing.
        """
        user = User.objects.get(username="test1")
        BillingInfo.objects.get_or_create(user=user, defaults={"country": "US"})
        plan_pricing = PlanPricing.objects.all()[0]

        order = Order(
            user=user,
            plan=plan_pricing.plan,
            pricing=plan_pricing.pricing,
            amount=Decimal("100.00"),
            completed=datetime(2024, 1, 15),
        )
        order.save()

        invoice = Invoice.create(order, Invoice.INVOICE_TYPES.INVOICE)
        self.assertIsNotNone(invoice)

        invoice.__dict__["unit_price_net"] = None
        invoice.__dict__["item_description"] = None
        invoice.__dict__["rebate"] = None

        with mock.patch.object(Invoice, "save"):
            credit_note = invoice.create_partial_credit_note(
                net_amount=Decimal("30.00"),
                tax_amount=Decimal("6.00"),
                reason="Partial refund with nullable fields",
            )

        self.assertEqual(credit_note.type, Invoice.INVOICE_TYPES.CREDIT_NOTE)
        self.assertEqual(credit_note.total_net, Decimal("-30.00"))
        self.assertEqual(credit_note.total, Decimal("-36.00"))
        self.assertEqual(credit_note.tax_total, Decimal("-6.00"))
        self.assertIn("Refund", credit_note.cancellation_reason)

    def test_cancel_invoice_with_all_fields_present(self):
        """Verify existing behavior is unchanged when all fields are present."""
        user = User.objects.get(username="test1")
        BillingInfo.objects.get_or_create(user=user, defaults={"country": "US"})
        plan_pricing = PlanPricing.objects.all()[0]

        order = Order(
            user=user,
            plan=plan_pricing.plan,
            pricing=plan_pricing.pricing,
            amount=plan_pricing.price,
            completed=datetime(2024, 6, 15),
        )
        order.save()

        invoice = Invoice.create(order, Invoice.INVOICE_TYPES.INVOICE)
        credit_note = invoice.cancel_invoice(reason="Full cancel")

        # All fields should be set (not None) on the credit note
        self.assertIsNotNone(credit_note.unit_price_net)
        self.assertEqual(credit_note.unit_price_net, -invoice.unit_price_net)
        self.assertIsNotNone(credit_note.rebate)
        self.assertEqual(credit_note.rebate, invoice.rebate)
        self.assertIsNotNone(credit_note.item_description)
        self.assertIn("Credit note", credit_note.item_description)


@transaction.atomic
def complete_order():
    user = User.objects.get(username="test1")

    plan_pricing = PlanPricing.objects.all()[0]
    o1 = Order(
        user=user,
        plan=plan_pricing.plan,
        pricing=plan_pricing.pricing,
        amount=plan_pricing.price,
    )
    o1.save()
    with freeze_time(random.choice(["2012-01-14", "2012-02-14"])):
        o1.complete_order()


def complete_concrete_order(order_id):
    order = Order.objects.get(id=order_id)
    order.complete_order()


class ConcurrentTestInvoice(TransactionTestCase):
    fixtures = ["initial_plan", "test_django-plans_auth", "test_django-plans_plans"]

    def test_invoice_number_monthly_duplicity(self):
        """
        Test for problem where two simultaneously created invoices had duplicate number
        """
        call_concurrently(15, complete_order)
        invoices = Invoice.objects.filter(type=Invoice.INVOICE_TYPES.INVOICE).order_by(
            "issued", "number"
        )

        first_december_number = 0
        for i in range(1, 15):
            invoice = invoices[i - 1]
            if invoice.issued.month == 2 and first_december_number == 0:
                first_december_number = i - 1
            invoice_number = i - first_december_number
            self.assertEqual(invoice.number, invoice_number)
            self.assertEqual(
                invoice.full_number,
                f"{invoice_number}/FV/0{1 if first_december_number == 0 else 2}/2012",
            )

    def test_duplicate_invoices(self):
        """
        Order.complete_order should not create duplicate invoice if called concurrently
        """
        biling_info = baker.make(BillingInfo)
        for i in range(20):  # Try this more times to increase chance of failure
            order = baker.make(Order, user=biling_info.user)
            Invoice.objects.all().delete()
            call_concurrently(3, complete_concrete_order, order_id=order.id)
            self.assertEqual(Invoice.objects.count(), 1)


class ConcurrentCompleteOrderTest(TransactionTestCase):
    """Verify that concurrent complete_order/return_order calls for the same
    user correctly serialize via select_for_update, so extensions stack and
    reductions subtract the right amount."""

    fixtures = ["initial_plan", "test_django-plans_auth", "test_django-plans_plans"]

    @staticmethod
    def _complete_order_in_thread(order_id, results, index):
        """Thread target: complete an order and close the DB connection."""
        try:
            order = Order.objects.get(id=order_id)
            order.complete_order()
            results[index] = True
        except Exception as e:
            results[index] = e
        finally:
            from django.db import connection

            connection.close()

    @staticmethod
    def _return_order_in_thread(order_id, results, index):
        try:
            order = Order.objects.get(id=order_id)
            order.return_order()
            results[index] = True
        except Exception as e:
            results[index] = e
        finally:
            from django.db import connection

            connection.close()

    def test_concurrent_complete_order_stacks_expire(self):
        import threading

        u = User.objects.get(username="test1")
        u.userplan.expire = localdate() + timedelta(days=50)
        u.userplan.save()
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)

        order_ids = []
        for _ in range(3):
            order = Order.objects.create(
                user=u,
                pricing=plan_pricing.pricing,
                amount=100,
                plan=plan_pricing.plan,
            )
            order_ids.append(order.id)

        results = [None] * 3
        threads = [
            threading.Thread(
                target=self._complete_order_in_thread, args=(oid, results, i)
            )
            for i, oid in enumerate(order_ids)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        for i, r in enumerate(results):
            if isinstance(r, Exception):
                raise r
            self.assertTrue(r, f"Thread {i} did not complete")

        u.userplan.refresh_from_db()
        self.assertEqual(
            u.userplan.expire,
            localdate() + timedelta(days=50 + 30 * 3),
        )
        self.assertEqual(
            Order.objects.filter(
                id__in=order_ids, status=Order.STATUS.COMPLETED
            ).count(),
            3,
        )

    def test_concurrent_return_order_reduces_correctly(self):
        """Complete 3 orders sequentially, return 2 concurrently — expire
        should reflect only the remaining 1 extension."""
        import threading

        u = User.objects.get(username="test1")
        u.userplan.expire = localdate() + timedelta(days=50)
        u.userplan.save()
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)

        orders = []
        for _ in range(3):
            order = Order.objects.create(
                user=u,
                pricing=plan_pricing.pricing,
                amount=100,
                plan=plan_pricing.plan,
            )
            order.complete_order()
            orders.append(order)

        u.userplan.refresh_from_db()
        self.assertEqual(
            u.userplan.expire,
            localdate() + timedelta(days=50 + 30 * 3),
        )

        results = [None] * 2
        threads = [
            threading.Thread(
                target=self._return_order_in_thread,
                args=(orders[i + 1].id, results, i),
            )
            for i in range(2)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        for i, r in enumerate(results):
            if isinstance(r, Exception):
                raise r
            self.assertTrue(r, f"Thread {i} did not complete")

        u.userplan.refresh_from_db()
        self.assertEqual(
            u.userplan.expire,
            localdate() + timedelta(days=50 + 30),
        )


class OrderTestCase(TestCase):
    fixtures = ["initial_plan", "test_django-plans_auth", "test_django-plans_plans"]

    def test_order_complete_order(self):
        u = User.objects.get(username="test1")
        u.userplan.expire = localdate() + timedelta(days=50)
        u.userplan.active = False
        u.userplan.save()
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)
        order = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
        )
        self.assertTrue(order.complete_order())
        self.assertEqual(
            u.userplan.expire,
            localdate()
            + timedelta(days=50)
            + timedelta(days=plan_pricing.pricing.period),
        )
        self.assertEqual(u.userplan.plan, plan_pricing.plan)
        self.assertEqual(u.userplan.active, True)
        self.assertEqual(order.status, 2)  # completed
        self.assertEqual(order.plan_extended_from, localdate() + timedelta(days=50))
        self.assertEqual(
            order.plan_extended_until,
            localdate()
            + timedelta(days=50)
            + timedelta(days=plan_pricing.pricing.period),
        )
        self.assertEqual(len(mail.outbox), 3)

    def test_order_complete_order_invalid(self):
        u = User.objects.get(username="test1")
        u.userplan.expire = localdate() + timedelta(days=5)
        u.userplan.active = False
        u.userplan.save()
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)
        order = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=PlanPricing.objects.all()[0].plan,
        )
        self.assertTrue(order.complete_order())
        self.assertEqual(u.userplan.expire, localdate() + timedelta(days=5))
        self.assertEqual(u.userplan.plan, plan_pricing.plan)
        self.assertEqual(u.userplan.active, False)
        self.assertEqual(order.status, 3)  # not valid

    def test_order_complete_order_completed(self):
        """Completed order doesn't get completed any more"""
        u = User.objects.get(username="test1")
        u.userplan.expire = localdate() + timedelta(days=50)
        u.userplan.active = False
        u.userplan.save()
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)
        order = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            completed=date(2010, 10, 10),
        )
        self.assertFalse(order.complete_order())

    def test_complete_order_userplan_linked_to_different_user(self):
        """complete_order must not crash on select_for_update when
        the Order's user has no UserPlan row in the DB, but has an
        ORM-cached userplan from a different user (e.g. baker creating
        an order with user__userplan=baker.make("UserPlan"))."""
        u = User.objects.get(username="test1")
        other_user = User.objects.get(username="test2")
        u.userplan.expire = localdate() + timedelta(days=50)
        u.userplan.save()
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)
        order = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
        )
        # Simulate baker's user__userplan=baker.make("UserPlan"):
        # the UserPlan row in DB points to other_user, but order.user
        # has an in-memory cached userplan attribute.
        cached_userplan = u.userplan
        UserPlan.objects.filter(user=other_user).delete()
        cached_userplan.user = other_user
        cached_userplan.save()
        # At this point u has no UserPlan in DB, but u.userplan is cached in memory
        self.assertTrue(order.complete_order())

    def test_return_order_new(self):
        u = User.objects.get(username="test1")
        u.userplan.expire = localdate() + timedelta(days=50)
        u.userplan.save()
        plan_pricing = PlanPricing.objects.filter(
            plan=u.userplan.plan, pricing__period__gt=0
        ).first()
        order = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )

        with self.assertRaisesRegex(
            ValueError,
            rf"^Cannot return order with status other than COMPLETED and NOT_VALID: "
            rf"{re.escape(str(Order.STATUS.NEW))}$",
        ):
            order.return_order()
        self.assertEqual(order.status, Order.STATUS.NEW)
        self.assertEqual(u.userplan.plan, plan_pricing.plan)
        self.assertEqual(u.userplan.expire, localdate() + timedelta(days=50))

    def test_return_order_completed(self):
        u = User.objects.get(username="test1")
        free_plan = Plan.objects.filter(planpricing__isnull=True).first()
        u.userplan.plan = free_plan
        u.userplan.expire = None
        u.userplan.save()
        plan_pricing = PlanPricing.objects.filter(pricing__period__gt=0).first()
        order = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order.complete_order()
        self.assertEqual(u.userplan.plan, plan_pricing.plan)

        order.return_order()

        self.assertEqual(order.status, Order.STATUS.RETURNED)
        # Refund fully unwinds the first purchase back to the pre-order
        # state: the user had the free plan with ``expire=None`` before, so
        # both the plan and expire are restored. Restoring the plan (not
        # just expire) is symmetric with what extend_account did and avoids
        # the inconsistent "paid plan with expire=None" state that the
        # consistency checks flag.
        self.assertEqual(u.userplan.plan, free_plan)
        self.assertIsNone(u.userplan.expire)

    def test_return_order_refunded_first_purchase_reverts_to_free(self):
        """Regression: a refunded first purchase (free -> paid) must not
        leave the user on the paid plan with ``expire=None``.

        Production scenario (BlenderKit user illiahabruskyi@gmail.com): an
        active free-plan user with ``expire=None`` bought a 30-day paid
        plan, then the payment was refunded. Before this fix reduce_account
        restored ``expire`` to None but left ``plan`` on the paid tier,
        producing a non-free UserPlan with no expiry - flagged by the
        ``check_userplan_active_missing_expire`` consistency check.
        """
        u = User.objects.get(username="test1")
        free_plan = Plan.objects.filter(planpricing__isnull=True).first()
        u.userplan.plan = free_plan
        u.userplan.expire = None
        u.userplan.active = True
        u.userplan.save()
        plan_pricing = PlanPricing.objects.filter(pricing__period__gt=0).first()
        self.assertFalse(plan_pricing.plan.is_free())
        order = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order.complete_order()
        # Sanity: completion put the user on the paid plan with an expiry.
        self.assertEqual(u.userplan.plan, plan_pricing.plan)
        self.assertIsNotNone(u.userplan.expire)

        order.return_order()

        u.userplan.refresh_from_db()
        self.assertEqual(u.userplan.plan, free_plan)
        self.assertIsNone(u.userplan.expire)
        self.assertTrue(u.userplan.active)
        # The exact invariant the consistency check enforces.
        self.assertFalse(not u.userplan.plan.is_free() and u.userplan.expire is None)

    def test_return_order_legacy_without_plan_snapshot_keeps_plan(self):
        """Backward compat: orders completed before ``userplan_plan_before``
        existed (recorded between migrations 0018 and 0019) reach the full
        unwind branch with no plan snapshot. Such a refund must still rewind
        ``expire`` to the pre-order None state without crashing and must
        leave ``plan`` untouched - it cannot do better without the snapshot,
        but it must never null the plan.
        """
        u = User.objects.get(username="test1")
        free_plan = Plan.objects.filter(planpricing__isnull=True).first()
        u.userplan.plan = free_plan
        u.userplan.expire = None
        u.userplan.active = True
        u.userplan.save()
        plan_pricing = PlanPricing.objects.filter(pricing__period__gt=0).first()
        order = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order.complete_order()
        # Emulate a legacy order: active/expire snapshots present, plan
        # snapshot missing (the field did not yet exist at completion time).
        order.userplan_plan_before = None
        order.save(update_fields=["userplan_plan_before"])
        self.assertIsNotNone(order.userplan_active_before)
        self.assertIsNone(order.userplan_plan_before_id)

        order.return_order()

        u.userplan.refresh_from_db()
        # ``expire`` is still rewound to the pre-order None state ...
        self.assertIsNone(u.userplan.expire)
        # ... but with no snapshot the plan is left as-is (never nulled).
        self.assertEqual(u.userplan.plan, plan_pricing.plan)

    def test_return_order_completed_then_same_plan(self):
        u = User.objects.get(username="test1")
        u.userplan.plan = (
            Plan.objects.annotate(
                planpricing_pricing_period_eq_30_exists=Exists(
                    PlanPricing.objects.filter(plan=OuterRef("pk"), pricing__period=30)
                ),
                planpricing_pricing_period_gt_30_exists=Exists(
                    PlanPricing.objects.filter(
                        plan=OuterRef("pk"), pricing__period__gt=30
                    )
                ),
            )
            .filter(
                planpricing_pricing_period_eq_30_exists=True,
                planpricing_pricing_period_gt_30_exists=True,
            )
            .first()
        )
        u.userplan.expire = localdate() + timedelta(days=50)
        u.userplan.save()
        plan_pricing = PlanPricing.objects.filter(
            plan=u.userplan.plan, pricing__period__gt=30
        ).first()
        order = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order.complete_order()
        plan_pricing_then = PlanPricing.objects.get(
            plan=plan_pricing.plan, pricing__period=30
        )
        order_then = Order.objects.create(
            user=u,
            pricing=plan_pricing_then.pricing,
            amount=100,
            plan=plan_pricing_then.plan,
            status=Order.STATUS.NEW,
        )
        order_then.complete_order()

        order.return_order()

        self.assertEqual(order.status, Order.STATUS.RETURNED)
        self.assertEqual(u.userplan.plan, plan_pricing_then.plan)
        self.assertEqual(u.userplan.expire, localdate() + timedelta(days=50 + 30))

    def test_return_order_completed_then_paid_plan(self):
        u = User.objects.get(username="test1")
        u.userplan.expire = localdate() + timedelta(days=50)
        u.userplan.save()
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)
        order = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order.complete_order()
        plan_pricing_then = (
            PlanPricing.objects.exclude(plan=plan_pricing.plan)
            .filter(pricing__period=365)
            .first()
        )
        order_then = Order.objects.create(
            user=u,
            pricing=plan_pricing_then.pricing,
            amount=100,
            plan=plan_pricing_then.plan,
            status=Order.STATUS.NEW,
        )
        with freeze_time(datetime.combine(u.userplan.expire, time(12))):
            order_then.complete_order()

        order.return_order()

        self.assertEqual(order.status, Order.STATUS.RETURNED)
        self.assertEqual(u.userplan.plan, plan_pricing_then.plan)
        self.assertEqual(u.userplan.expire, localdate() + timedelta(days=50 + 365))

    def test_return_order_completed_then_free_plan(self):
        u = User.objects.get(username="test1")
        u.userplan.expire = localdate() + timedelta(days=50)
        u.userplan.save()
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)
        order = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order.complete_order()
        plan_then = (
            Plan.objects.exclude(pk=plan_pricing.plan.pk)
            .filter(planpricing__isnull=True)
            .first()
        )
        u.userplan.extend_account(plan_then, None)

        order.return_order()

        self.assertEqual(order.status, Order.STATUS.RETURNED)
        self.assertEqual(u.userplan.plan, plan_then)
        self.assertIsNone(u.userplan.expire)

    def test_return_order_not_valid(self):
        u = User.objects.get(username="test1")
        u.userplan.expire = localdate() + timedelta(days=50)
        u.userplan.save()
        plan_user = u.userplan.plan
        plan_pricing = (
            PlanPricing.objects.exclude(plan=u.userplan.plan)
            .filter(pricing__period__gt=0)
            .first()
        )
        order = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order.complete_order()

        order.return_order()

        self.assertEqual(order.status, Order.STATUS.RETURNED)
        self.assertEqual(u.userplan.plan, plan_user)
        self.assertEqual(u.userplan.expire, localdate() + timedelta(days=50))

    def test_return_order_canceled(self):
        u = User.objects.get(username="test1")
        u.userplan.expire = localdate() + timedelta(days=50)
        u.userplan.save()
        plan_pricing = PlanPricing.objects.filter(
            plan=u.userplan.plan, pricing__period__gt=0
        ).first()
        order = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.CANCELED,
        )

        with self.assertRaisesRegex(
            ValueError,
            rf"^Cannot return order with status other than COMPLETED and NOT_VALID: "
            rf"{re.escape(str(Order.STATUS.CANCELED))}$",
        ):
            order.return_order()
        self.assertEqual(order.status, Order.STATUS.CANCELED)
        self.assertEqual(u.userplan.plan, plan_pricing.plan)
        self.assertEqual(u.userplan.expire, localdate() + timedelta(days=50))

    def test_return_order_returned(self):
        u = User.objects.get(username="test1")
        u.userplan.expire = localdate() + timedelta(days=50)
        u.userplan.save()
        plan_pricing = PlanPricing.objects.filter(
            plan=u.userplan.plan, pricing__period__gt=0
        ).first()
        order = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order.complete_order()
        order.return_order()

        order.return_order()

        self.assertEqual(order.status, Order.STATUS.RETURNED)
        self.assertEqual(u.userplan.plan, plan_pricing.plan)
        self.assertEqual(u.userplan.expire, localdate() + timedelta(days=50))

    def test_complete_order_snapshots_userplan_state(self):
        """complete_order must snapshot UserPlan.expire/active/plan before
        extend_account so return_order can restore them."""
        u = User.objects.get(username="test1")
        plan_before = u.userplan.plan
        u.userplan.expire = localdate() + timedelta(days=50)
        u.userplan.active = False
        u.userplan.save()
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)
        order = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )

        order.complete_order()

        order.refresh_from_db()
        self.assertEqual(order.userplan_expire_before, localdate() + timedelta(days=50))
        self.assertEqual(order.userplan_active_before, False)
        self.assertEqual(order.userplan_plan_before, plan_before)

    def test_return_order_after_extension_from_expired_plan(self):
        """Refunding an order that was completed against an *expired*
        UserPlan must restore expire to where it was before the order ran,
        not blindly subtract pricing.period.

        This is the production bug captured in
        https://www.blenderkit.com refund of Order #525417: the user's
        plan had expired (expire=2026-04-25, active=False). complete_order
        ran 13 days later and extend_account jumped expire forward to
        ``today + 31`` = 2026-06-08 (not ``previous_expire + 31``). With
        the legacy ``expire -= pricing.period`` rewind, refund left expire
        at 2026-05-08 - 13 days *later* than the user's actual ledger
        entitlement of 2026-04-25.
        """
        u = User.objects.get(username="test1")
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)
        previous_expire = localdate() - timedelta(days=13)
        u.userplan.expire = previous_expire
        u.userplan.active = False
        u.userplan.save()

        order = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order.complete_order()
        # Sanity: extend_account jumped expire forward to today + period
        # (NOT previous_expire + period).
        u.userplan.refresh_from_db()
        self.assertEqual(u.userplan.expire, localdate() + timedelta(days=30))

        order.return_order()

        u.userplan.refresh_from_db()
        # Expire must be restored exactly to the snapshot, not
        # ``after_extend - pricing.period`` which would leave it at
        # ``localdate()`` and 13 days too late.
        self.assertEqual(u.userplan.expire, previous_expire)
        self.assertEqual(u.userplan.active, False)

    def test_return_order_for_older_order_after_subsequent_extension(self):
        """Refunding an older order while a newer one has further extended
        the plan must remove only the older order's contribution, not its
        full pricing.period from the current expire."""
        u = User.objects.get(username="test1")
        u.userplan.plan = (
            Plan.objects.annotate(
                planpricing_pricing_period_eq_30_exists=Exists(
                    PlanPricing.objects.filter(plan=OuterRef("pk"), pricing__period=30)
                ),
                planpricing_pricing_period_gt_30_exists=Exists(
                    PlanPricing.objects.filter(
                        plan=OuterRef("pk"), pricing__period__gt=30
                    )
                ),
            )
            .filter(
                planpricing_pricing_period_eq_30_exists=True,
                planpricing_pricing_period_gt_30_exists=True,
            )
            .first()
        )
        u.userplan.expire = localdate() + timedelta(days=50)
        u.userplan.active = True
        u.userplan.save()
        plan_pricing_first = PlanPricing.objects.filter(
            plan=u.userplan.plan, pricing__period__gt=30
        ).first()
        plan_pricing_then = PlanPricing.objects.get(
            plan=plan_pricing_first.plan, pricing__period=30
        )

        order_first = Order.objects.create(
            user=u,
            pricing=plan_pricing_first.pricing,
            amount=100,
            plan=plan_pricing_first.plan,
            status=Order.STATUS.NEW,
        )
        order_first.complete_order()
        order_then = Order.objects.create(
            user=u,
            pricing=plan_pricing_then.pricing,
            amount=100,
            plan=plan_pricing_then.plan,
            status=Order.STATUS.NEW,
        )
        order_then.complete_order()

        order_first.return_order()

        u.userplan.refresh_from_db()
        # Only the first order's extension is rewound; ``order_then`` keeps
        # its 30 days on top of the 50 the user already had.
        self.assertEqual(u.userplan.expire, localdate() + timedelta(days=50 + 30))
        # ``order_then`` is still in effect, so the user must remain
        # active even though we restored a snapshot taken before
        # ``order_then`` existed.
        self.assertTrue(u.userplan.active)

    def test_return_order_lifo_three_orders_unwinds_cleanly(self):
        """Three sequential extensions refunded newest-to-oldest must
        each restore the exact pre-order state. This verifies the
        snapshot path stacks correctly across multiple refunds."""
        u = User.objects.get(username="test1")
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)
        u.userplan.expire = localdate() + timedelta(days=10)
        u.userplan.active = True
        u.userplan.save()

        orders = []
        for _ in range(3):
            o = Order.objects.create(
                user=u,
                pricing=plan_pricing.pricing,
                amount=100,
                plan=plan_pricing.plan,
                status=Order.STATUS.NEW,
            )
            o.complete_order()
            orders.append(o)

        u.userplan.refresh_from_db()
        self.assertEqual(u.userplan.expire, localdate() + timedelta(days=10 + 90))

        orders[2].return_order()
        u.userplan.refresh_from_db()
        self.assertEqual(u.userplan.expire, localdate() + timedelta(days=10 + 60))
        self.assertTrue(u.userplan.active)

        orders[1].return_order()
        u.userplan.refresh_from_db()
        self.assertEqual(u.userplan.expire, localdate() + timedelta(days=10 + 30))
        self.assertTrue(u.userplan.active)

        orders[0].return_order()
        u.userplan.refresh_from_db()
        self.assertEqual(u.userplan.expire, localdate() + timedelta(days=10))
        self.assertTrue(u.userplan.active)

    def test_return_order_fifo_fresh_start_with_newer_continuation(self):
        """Refund the older fresh-start order while a newer continuation
        order is still in effect. Expire must rewind by the older order's
        window only (the lapsed days before it were never paid for), and
        ``active`` must be derived from the resulting (still-future)
        expire instead of the order's snapshot ``active_before=False``."""
        u = User.objects.get(username="test1")
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)
        previous_expire = localdate() - timedelta(days=13)
        u.userplan.expire = previous_expire
        u.userplan.active = False
        u.userplan.save()

        order_fresh_start = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order_fresh_start.complete_order()
        order_continuation = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order_continuation.complete_order()

        u.userplan.refresh_from_db()
        self.assertEqual(u.userplan.expire, localdate() + timedelta(days=60))
        self.assertTrue(u.userplan.active)

        order_fresh_start.return_order()

        u.userplan.refresh_from_db()
        # Without the older order, ``order_continuation`` would have
        # started today: its 30 days remain -> ``today+30``.
        self.assertEqual(u.userplan.expire, localdate() + timedelta(days=30))
        # Order_continuation still extends past today, so user stays
        # active even though the refunded order's snapshot said False.
        self.assertTrue(u.userplan.active)

    def test_return_order_fifo_none_before_with_newer_continuation(self):
        """Refund the older order whose snapshot has
        ``userplan_expire_before=None`` while a newer continuation order
        is in effect. Expire must lose only the older order's
        ``pricing.period`` contribution (not collapse to None) and
        ``active`` must stay True because the newer order still extends
        past today."""
        u = User.objects.get(username="test1")
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)
        u.userplan.expire = None
        u.userplan.active = False
        u.userplan.save()

        order_none_before = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order_none_before.complete_order()
        order_continuation = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order_continuation.complete_order()

        u.userplan.refresh_from_db()
        self.assertEqual(u.userplan.expire, localdate() + timedelta(days=60))

        order_none_before.return_order()

        u.userplan.refresh_from_db()
        # Refund must subtract pricing.period (30) instead of nulling
        # expire - ``order_continuation`` still holds the user past
        # ``order_none_before.plan_extended_until``.
        self.assertEqual(u.userplan.expire, localdate() + timedelta(days=30))
        self.assertTrue(u.userplan.active)

    def test_return_order_lifo_after_none_before_then_continuation(self):
        """Same setup as the FIFO ``None``-before test, but refund
        newest-to-oldest. After both refunds the user must end up in
        the exact pre-order state: ``expire=None``, ``active=False``."""
        u = User.objects.get(username="test1")
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)
        u.userplan.expire = None
        u.userplan.active = False
        u.userplan.save()

        order_none_before = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order_none_before.complete_order()
        order_continuation = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order_continuation.complete_order()

        order_continuation.return_order()
        u.userplan.refresh_from_db()
        self.assertEqual(u.userplan.expire, localdate() + timedelta(days=30))
        self.assertTrue(u.userplan.active)

        order_none_before.return_order()
        u.userplan.refresh_from_db()
        # Final state is the original pre-order state: no expire, no
        # active. The ``None``-before snapshot collapses expire to None
        # because no later order extends past plan_extended_until any
        # more, and active falls back to the snapshot.
        self.assertIsNone(u.userplan.expire)
        self.assertFalse(u.userplan.active)

    def test_return_order_mid_chain_shifts_later_order_window(self):
        """Refunding an older order must slide later stacked orders'
        plan_extended_from/until back by the refunded delta, so the
        invariant ``expire == last completed order's plan_extended_until``
        survives a mid-chain refund. Without the shift, the later order
        keeps describing days the user no longer owns - and host apps that
        schedule period-based processing by those dates work on a window
        that no longer exists."""
        u = User.objects.get(username="test1")
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)
        u.userplan.expire = localdate() + timedelta(days=10)
        u.userplan.active = True
        u.userplan.save()

        order_first = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order_first.complete_order()
        order_then = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order_then.complete_order()
        order_then_from = order_then.plan_extended_from
        order_then_until = order_then.plan_extended_until

        order_first.return_order()

        order_then.refresh_from_db()
        self.assertEqual(
            order_then.plan_extended_from, order_then_from - timedelta(days=30)
        )
        self.assertEqual(
            order_then.plan_extended_until, order_then_until - timedelta(days=30)
        )
        # Duration is preserved, so ``order_then`` itself stays refundable
        # (return_order asserts until - from == pricing.period).
        u.userplan.refresh_from_db()
        self.assertEqual(u.userplan.expire, order_then.plan_extended_until)
        # The refunded order's own window is untouched - it documents what
        # the order did when it completed.
        order_first.refresh_from_db()
        self.assertEqual(
            order_first.plan_extended_until - order_first.plan_extended_from,
            timedelta(days=30),
        )

    def test_return_order_fifo_after_mid_chain_shift_rewinds_both(self):
        """Refunding oldest-to-newest must take back every order's days.
        After the shift, the later order's ``userplan_expire_before``
        snapshot has to slide with its window, otherwise its own refund
        computes ``until - expire_before == 0`` and the user keeps the paid
        days."""
        u = User.objects.get(username="test1")
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)
        previous_expire = localdate() + timedelta(days=10)
        u.userplan.expire = previous_expire
        u.userplan.active = True
        u.userplan.save()

        order_first = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order_first.complete_order()
        order_then = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order_then.complete_order()

        order_first.return_order()
        order_then.refresh_from_db()
        order_then.return_order()

        u.userplan.refresh_from_db()
        self.assertEqual(u.userplan.expire, previous_expire)

    def test_return_order_mid_chain_shifts_fresh_start_by_its_window(self):
        """A fresh-start order that extended out of an expired state, with
        a later order stacked on it, removes only its own window: the later
        order slides back by pricing.period, not by the lapsed days too."""
        u = User.objects.get(username="test1")
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)
        previous_expire = localdate() - timedelta(days=13)
        u.userplan.expire = previous_expire
        u.userplan.active = False
        u.userplan.save()

        order_fresh_start = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order_fresh_start.complete_order()
        order_continuation = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order_continuation.complete_order()
        continuation_until = order_continuation.plan_extended_until

        order_fresh_start.return_order()

        order_continuation.refresh_from_db()
        self.assertEqual(
            order_continuation.plan_extended_until,
            continuation_until - timedelta(days=30),
        )
        u.userplan.refresh_from_db()
        self.assertEqual(u.userplan.expire, order_continuation.plan_extended_until)

    def test_return_order_fresh_start_paid_twice_keeps_the_other_payment(self):
        """Paying twice for a lapsed plan and refunding the first payment
        must leave exactly the second payment's period.

        BlenderKit payment 700602: plan lapsed 24 days earlier, two orders
        completed the same day; refunding the first one rewound expire by
        until - expire_before (55 days) instead of its 31-day window, which
        left the second payment 7 of its 31 days."""
        u = User.objects.get(username="test1")
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)
        u.userplan.expire = localdate() - timedelta(days=24)
        u.userplan.active = False
        u.userplan.save()
        first_payment, second_payment = [
            Order.objects.create(
                user=u,
                pricing=plan_pricing.pricing,
                amount=100,
                plan=plan_pricing.plan,
                status=Order.STATUS.NEW,
            )
            for _ in range(2)
        ]
        first_payment.complete_order()
        second_payment.complete_order()

        first_payment.return_order()

        u.userplan.refresh_from_db()
        self.assertEqual(u.userplan.expire, localdate() + timedelta(days=30))
        second_payment.refresh_from_db()
        self.assertEqual(second_payment.plan_extended_from, localdate())
        self.assertEqual(second_payment.plan_extended_until, u.userplan.expire)

    def test_return_order_fresh_start_paid_twice_refunded_both_restores_lapse(self):
        u = User.objects.get(username="test1")
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)
        lapsed = localdate() - timedelta(days=24)
        u.userplan.expire = lapsed
        u.userplan.active = False
        u.userplan.save()
        first_payment, second_payment = [
            Order.objects.create(
                user=u,
                pricing=plan_pricing.pricing,
                amount=100,
                plan=plan_pricing.plan,
                status=Order.STATUS.NEW,
            )
            for _ in range(2)
        ]
        first_payment.complete_order()
        second_payment.complete_order()

        first_payment.return_order()
        second_payment.refresh_from_db()
        second_payment.return_order()

        u.userplan.refresh_from_db()
        self.assertEqual(u.userplan.expire, lapsed)
        self.assertFalse(u.userplan.active)

    def test_return_order_fresh_start_paid_twice_bulk_refund_restores_lapse(self):
        """The admin action returns orders loaded from one queryset: the
        second one must not refund with the snapshot from before the first
        refund shifted it."""
        u = User.objects.get(username="test1")
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)
        lapsed = localdate() - timedelta(days=24)
        u.userplan.expire = lapsed
        u.userplan.active = False
        u.userplan.save()
        for _ in range(2):
            Order.objects.create(
                user=u,
                pricing=plan_pricing.pricing,
                amount=100,
                plan=plan_pricing.plan,
                status=Order.STATUS.NEW,
            ).complete_order()

        for order in list(
            Order.objects.filter(user=u, status=Order.STATUS.COMPLETED).order_by("pk")
        ):
            order.return_order()

        u.userplan.refresh_from_db()
        self.assertEqual(u.userplan.expire, lapsed)
        self.assertFalse(u.userplan.active)

    def test_return_order_keeps_an_extension_granted_without_an_order(self):
        u = User.objects.get(username="test1")
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)
        u.userplan.expire = localdate()
        u.userplan.save()

        def complete():
            order = Order.objects.create(
                user=u,
                pricing=plan_pricing.pricing,
                amount=100,
                plan=plan_pricing.plan,
                status=Order.STATUS.NEW,
            )
            order.complete_order()
            return order

        first = complete()
        u.userplan.refresh_from_db()
        u.userplan.extend_account(plan_pricing.plan, plan_pricing.pricing)
        complete()

        first.return_order()

        u.userplan.refresh_from_db()
        self.assertEqual(u.userplan.expire, localdate() + timedelta(days=60))

    def test_return_order_validates_the_window_it_refunds(self):
        u = User.objects.get(username="test1")
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)
        u.userplan.expire = localdate() + timedelta(days=10)
        u.userplan.save()
        order = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order.complete_order()
        stale = Order.objects.get(pk=order.pk)
        Order.objects.filter(pk=order.pk).update(
            plan_extended_until=order.plan_extended_until + timedelta(days=30)
        )

        with self.assertRaisesMessage(ValueError, "Invalid order state"):
            stale.return_order()

        u.userplan.refresh_from_db()
        self.assertEqual(u.userplan.expire, localdate() + timedelta(days=40))

    def test_return_order_last_order_leaves_earlier_windows_alone(self):
        """Refunding the newest order must not touch earlier orders'
        windows - only orders stacked *after* the returned one shift."""
        u = User.objects.get(username="test1")
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)
        u.userplan.expire = localdate() + timedelta(days=10)
        u.userplan.active = True
        u.userplan.save()

        order_first = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order_first.complete_order()
        order_then = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order_then.complete_order()
        order_first_from = order_first.plan_extended_from
        order_first_until = order_first.plan_extended_until

        order_then.return_order()

        order_first.refresh_from_db()
        self.assertEqual(order_first.plan_extended_from, order_first_from)
        self.assertEqual(order_first.plan_extended_until, order_first_until)
        u.userplan.refresh_from_db()
        self.assertEqual(u.userplan.expire, order_first.plan_extended_until)

    def test_return_order_corrupt_snapshot_never_shifts_later_orders_forward(self):
        """A corrupt snapshot (``userplan_expire_before`` recorded *after*
        the order's own ``plan_extended_until``) must not shift later
        orders forward or be handed over to them. With a later order
        stacked on it the refund rewinds by pricing.period, so the later
        order slides back by that."""
        u = User.objects.get(username="test1")
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)
        u.userplan.expire = localdate() + timedelta(days=10)
        u.userplan.active = True
        u.userplan.save()

        order_first = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order_first.complete_order()
        order_then = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order_then.complete_order()
        order_then_from = order_then.plan_extended_from
        order_then_until = order_then.plan_extended_until

        # Corrupt the snapshot: pretend the pre-order expire was later than
        # the extension the order recorded.
        order_first.userplan_expire_before = (
            order_first.plan_extended_until + timedelta(days=10)
        )
        order_first.save()

        order_first.return_order()

        order_then.refresh_from_db()
        self.assertEqual(
            order_then.plan_extended_from, order_then_from - timedelta(days=30)
        )
        self.assertEqual(
            order_then.plan_extended_until, order_then_until - timedelta(days=30)
        )
        # The corrupt snapshot is not handed over: refunding order_then
        # must not grow expire.
        u.userplan.refresh_from_db()
        expire_before_second_refund = u.userplan.expire
        order_then.return_order()
        u.userplan.refresh_from_db()
        self.assertLessEqual(u.userplan.expire, expire_before_second_refund)

    def test_return_order_isolated_none_before_restores_none(self):
        """Single order extending out of expire=None: refund must
        restore expire to None and active to the pre-order snapshot."""
        u = User.objects.get(username="test1")
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)
        u.userplan.expire = None
        u.userplan.active = False
        u.userplan.save()

        order = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order.complete_order()
        u.userplan.refresh_from_db()
        self.assertEqual(u.userplan.expire, localdate() + timedelta(days=30))

        order.return_order()

        u.userplan.refresh_from_db()
        self.assertIsNone(u.userplan.expire)
        self.assertFalse(u.userplan.active)

    def test_return_order_active_boundary_expire_today_keeps_active(self):
        """If a refund leaves ``expire`` exactly equal to today, the
        user's plan is still valid for today and must stay active.
        Mirrors ``UserPlan.is_expired`` (``expire < today`` -> expired)."""
        u = User.objects.get(username="test1")
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)
        u.userplan.expire = localdate()
        u.userplan.active = True
        u.userplan.save()

        order = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.NEW,
        )
        order.complete_order()
        u.userplan.refresh_from_db()
        self.assertEqual(u.userplan.expire, localdate() + timedelta(days=30))

        order.return_order()

        u.userplan.refresh_from_db()
        self.assertEqual(u.userplan.expire, localdate())
        self.assertTrue(u.userplan.active)

    def test_return_order_legacy_without_snapshot_falls_back_to_subtraction(self):
        """Orders completed before the snapshot fields existed have
        ``userplan_active_before=None``. ``return_order`` must keep the
        legacy ``expire -= pricing.period`` rewind for them so existing
        production data refunds the same way it did before the upgrade."""
        u = User.objects.get(username="test1")
        u.userplan.expire = localdate() + timedelta(days=80)
        u.userplan.active = True
        u.userplan.save()
        plan_pricing = PlanPricing.objects.get(plan=u.userplan.plan, pricing__period=30)
        # Simulate a legacy completed order: snapshot fields stay None,
        # plan_extended_from / plan_extended_until populated as before.
        legacy_order = Order.objects.create(
            user=u,
            pricing=plan_pricing.pricing,
            amount=100,
            plan=plan_pricing.plan,
            status=Order.STATUS.COMPLETED,
            completed=now(),
            plan_extended_from=localdate() + timedelta(days=50),
            plan_extended_until=localdate() + timedelta(days=80),
            userplan_expire_before=None,
            userplan_active_before=None,
        )

        legacy_order.return_order()

        u.userplan.refresh_from_db()
        self.assertEqual(u.userplan.expire, localdate() + timedelta(days=50))

    def test_amount_taxed_none(self):
        o = Order()
        o.amount = Decimal(123)
        o.tax = None
        self.assertEqual(o.total(), Decimal("123"))

    def test_amount_taxed_0(self):
        o = Order()
        o.amount = Decimal(123)
        o.tax = Decimal(0)
        self.assertEqual(o.total(), Decimal("123"))

    def test_amount_taxed_23(self):
        o = Order()
        o.amount = Decimal(123)
        o.tax = Decimal(23)
        self.assertEqual(o.total(), Decimal("151.29"))


class PlanChangePolicyTestCase(TestCase):
    fixtures = ["initial_plan", "test_django-plans_auth", "test_django-plans_plans"]

    def setUp(self):
        self.policy = PlanChangePolicy()

    def test_calculate_day_cost(self):
        plan = Plan.objects.get(pk=5)
        self.assertEqual(self.policy._calculate_day_cost(plan, 13), Decimal("6.67"))

    def test_calculate_day_cost_prefers_the_renewable_pricing_of_equal_length(self):
        """A plan selling a monthly subscription next to a 30-day trial must
        always be priced by the subscription, whichever row comes first."""
        plan = Plan.objects.create(
            name="Two monthlies", slug="two-monthlies", available=True
        )
        monthly = Pricing.objects.create(name="Monthly", period=30)
        trial = Pricing.objects.create(name="Trial", period=30)
        PlanPricing.objects.create(
            plan=plan,
            pricing=trial,
            price=Decimal("19.90"),
            has_automatic_renewal=False,
        )
        PlanPricing.objects.create(
            plan=plan,
            pricing=monthly,
            price=Decimal("17.90"),
            has_automatic_renewal=True,
        )
        self.assertEqual(self.policy._calculate_day_cost(plan, 3), Decimal("0.60"))

        cheaper_trial = Plan.objects.create(
            name="Cheaper trial", slug="cheaper-trial", available=True
        )
        PlanPricing.objects.create(
            plan=cheaper_trial,
            pricing=monthly,
            price=Decimal("48.00"),
            has_automatic_renewal=True,
        )
        PlanPricing.objects.create(
            plan=cheaper_trial,
            pricing=trial,
            price=Decimal("40.00"),
            has_automatic_renewal=False,
        )
        self.assertEqual(
            self.policy._calculate_day_cost(cheaper_trial, 3), Decimal("1.60")
        )

    def test_get_change_price(self):
        p1 = Plan.objects.get(pk=3)
        p2 = Plan.objects.get(pk=4)
        self.assertEqual(self.policy.get_change_price(p1, p2, 23), Decimal("7.82"))
        self.assertEqual(self.policy.get_change_price(p2, p1, 23), None)

    def test_get_change_price1(self):
        p1 = Plan.objects.get(pk=3)
        p2 = Plan.objects.get(pk=4)
        self.assertEqual(self.policy.get_change_price(p1, p2, 53), Decimal("18.02"))
        self.assertEqual(self.policy.get_change_price(p2, p1, 53), None)

    def test_get_change_price2(self):
        p1 = Plan.objects.get(pk=3)
        p2 = Plan.objects.get(pk=4)
        self.assertEqual(self.policy.get_change_price(p1, p2, -53), None)
        self.assertEqual(self.policy.get_change_price(p1, p2, 0), None)

    def test_get_change_price_without_expiry(self):
        p1 = Plan.objects.get(pk=3)
        p2 = Plan.objects.get(pk=4)
        self.assertEqual(self.policy.get_change_price(p1, p2, None), Decimal("10.20"))
        self.assertEqual(self.policy.get_change_price(p2, p1, None), None)


class StandardPlanChangePolicyTestCase(TestCase):
    fixtures = ["initial_plan", "test_django-plans_auth", "test_django-plans_plans"]

    def setUp(self):
        self.policy = StandardPlanChangePolicy()

    def test_get_change_price(self):
        p1 = Plan.objects.get(pk=3)
        p2 = Plan.objects.get(pk=4)
        self.assertEqual(self.policy.get_change_price(p1, p2, 23), Decimal("8.60"))
        self.assertEqual(self.policy.get_change_price(p2, p1, 23), None)


class EUTaxationPolicyTestCase(TestCase):
    def setUp(self):
        self.policy = EUTaxationPolicy()

    def test_none(self):
        with self.settings(PLANS_TAX=Decimal("23.0"), PLANS_TAX_COUNTRY="PL"):
            self.assertEqual(
                self.policy.get_tax_rate(None, None), (Decimal("23.0"), True)
            )

    def test_private_nonEU(self):
        with self.settings(PLANS_TAX=Decimal("23.0"), PLANS_TAX_COUNTRY="PL"):
            self.assertEqual(self.policy.get_tax_rate(None, "RU"), (None, True))

    def test_private_EU_same(self):
        with self.settings(PLANS_TAX=Decimal("23.0"), PLANS_TAX_COUNTRY="PL"):
            self.assertEqual(
                self.policy.get_tax_rate(None, "PL"), (Decimal("23.0"), True)
            )

    def test_private_EU_notsame(self):
        with self.settings(PLANS_TAX=Decimal("23.0"), PLANS_TAX_COUNTRY="PL"):
            self.assertEqual(
                self.policy.get_tax_rate(None, "AT"), (Decimal("20.0"), True)
            )

    def test_company_nonEU(self):
        with self.settings(PLANS_TAX=Decimal("23.0"), PLANS_TAX_COUNTRY="PL"):
            self.assertEqual(self.policy.get_tax_rate("123456", "RU"), (None, True))

    def test_company_EU_same(self):
        with self.settings(PLANS_TAX=Decimal("23.0"), PLANS_TAX_COUNTRY="PL"):
            self.assertEqual(
                self.policy.get_tax_rate("123456", "PL"), (Decimal("23.0"), True)
            )

    def test_company_EU_GR_vies_tax(self):
        """
        Test, that greece has VAT OK. Greece has code GR in django-countries, but EL in VIES
        Tax ID is not valid VAT ID, so tax is counted
        """
        self.assertEqual(self.policy.get_tax_rate("123456", "GR"), (24, False))

    @mock.patch("stdnum.eu.vat.check_vies")
    def test_company_EU_GR_vies_zero(self, mock_check):
        """
        Test, that greece has VAT OK. Greece has code GR in django-countries, but EL in VIES
        Tax ID is valid VAT ID, so no tax is counted
        """
        mock_check.return_value = {"valid": True}
        self.assertEqual(self.policy.get_tax_rate("EL090145420", "GR"), (None, True))

    @mock.patch("stdnum.eu.vat.check_vies")
    def test_company_EU_notsame_vies_ok(self, mock_check):
        mock_check.return_value = {"valid": True}
        with self.settings(PLANS_TAX=Decimal("23.0"), PLANS_TAX_COUNTRY="PL"):
            self.assertEqual(self.policy.get_tax_rate("123456", "AT"), (None, True))

    @mock.patch("stdnum.eu.vat.check_vies")
    def test_company_EU_notsame_vies_not_ok(self, mock_check):
        mock_check.return_value = {"valid": False}
        with self.settings(PLANS_TAX=Decimal("23.0"), PLANS_TAX_COUNTRY="PL"):
            self.assertEqual(
                self.policy.get_tax_rate("123456", "AT"), (Decimal("20.0"), True)
            )

    @mock.patch("stdnum.eu.vat.check_vies")
    def test_company_EU_vies_transport_error(self, mock_check):
        """Test VIES TransportError fallback (e.g., CloudFront 403, network issues)."""
        from zeep.exceptions import TransportError

        mock_check.side_effect = TransportError(
            "Server returned response (403) with invalid XML"
        )
        with self.settings(PLANS_TAX=Decimal("23.0"), PLANS_TAX_COUNTRY="PL"):
            # Should fall back to country VAT rate (Austria: 20%)
            rate, success = self.policy.get_tax_rate("AT123456789", "AT")
            self.assertEqual(rate, Decimal("20.0"))
            self.assertFalse(success)  # Indicates fallback was used

    @mock.patch("stdnum.eu.vat.check_vies")
    def test_company_EU_vies_xml_syntax_error(self, mock_check):
        """Test VIES XMLSyntaxError fallback (e.g., HTML error page instead of WSDL)."""
        from zeep.exceptions import XMLSyntaxError

        mock_check.side_effect = XMLSyntaxError(
            "Invalid XML content received (xmlParseEntityRef: no name, line 12, column 48)"
        )
        with self.settings(PLANS_TAX=Decimal("23.0"), PLANS_TAX_COUNTRY="PL"):
            # Should fall back to country VAT rate (Germany: 19%)
            rate, success = self.policy.get_tax_rate("DE123456789", "DE")
            self.assertEqual(rate, Decimal("19.0"))
            self.assertFalse(success)  # Indicates fallback was used

    @mock.patch("plans.taxation.eu.time.sleep")
    @mock.patch("stdnum.eu.vat.check_vies")
    def test_vies_transient_fault_retried(self, mock_check, mock_sleep):
        """
        MS_MAX_CONCURRENT_REQ is a seconds-scale VIES throttle: a renewal
        batch fires many checks at once and the member state rejects some.
        The check must be retried with backoff instead of falling back.
        """
        from zeep.exceptions import Fault

        mock_check.side_effect = [
            Fault("MS_MAX_CONCURRENT_REQ"),
            Fault("MS_MAX_CONCURRENT_REQ"),
            {"valid": True},
        ]
        with self.settings(PLANS_TAX=Decimal("23.0"), PLANS_TAX_COUNTRY="PL"):
            self.assertEqual(
                self.policy.get_tax_rate("AT123456789", "AT"), (None, True)
            )
        self.assertEqual(mock_check.call_count, 3)
        self.assertEqual(mock_sleep.call_count, 2)

    @mock.patch("plans.taxation.eu.time.sleep")
    @mock.patch("stdnum.eu.vat.check_vies")
    def test_vies_transient_fault_exhausted_falls_back(self, mock_check, mock_sleep):
        from zeep.exceptions import Fault

        mock_check.side_effect = Fault("GLOBAL_MAX_CONCURRENT_REQ")
        with self.settings(PLANS_TAX=Decimal("23.0"), PLANS_TAX_COUNTRY="PL"):
            rate, success = self.policy.get_tax_rate("AT123456789", "AT")
        self.assertEqual(rate, Decimal("20.0"))
        self.assertFalse(success)
        self.assertEqual(mock_check.call_count, 3)

    @mock.patch("plans.taxation.eu.time.sleep")
    @mock.patch("stdnum.eu.vat.check_vies")
    def test_vies_non_transient_fault_not_retried(self, mock_check, mock_sleep):
        """An INVALID_INPUT fault is deterministic - retrying is useless."""
        from zeep.exceptions import Fault

        mock_check.side_effect = Fault("INVALID_INPUT")
        with self.settings(PLANS_TAX=Decimal("23.0"), PLANS_TAX_COUNTRY="PL"):
            rate, success = self.policy.get_tax_rate("AT123456789", "AT")
        self.assertEqual(rate, Decimal("20.0"))
        self.assertFalse(success)
        self.assertEqual(mock_check.call_count, 1)
        mock_sleep.assert_not_called()


class BillingInfoTestCase(TestCase):
    def test_clean_tax_number(self):
        with self.assertRaises(ValidationError):
            BillingInfo.clean_tax_number("123456", "CZ")

    def test_clean_tax_number_valid(self):
        self.assertEqual(BillingInfo.clean_tax_number("48136450", "CZ"), "CZ48136450")

    def test_clean_tax_number_valid_space(self):
        self.assertEqual(BillingInfo.clean_tax_number("48 136 450", "CZ"), "CZ48136450")

    def test_clean_tax_number_valid_with_country(self):
        self.assertEqual(BillingInfo.clean_tax_number("CZ48136450", "CZ"), "CZ48136450")

    def test_clean_tax_number_valid_with_country_GR(self):
        self.assertEqual(
            BillingInfo.clean_tax_number("GR104594676", "GR"), "EL104594676"
        )

    def test_clean_tax_number_valid_with_country_EL(self):
        self.assertEqual(
            BillingInfo.clean_tax_number("EL104594676", "GR"), "EL104594676"
        )

    def test_clean_tax_number_vat_id_is_not_correct(self):
        with self.assertRaisesRegex(ValidationError, "VAT ID is not correct"):
            BillingInfo.clean_tax_number("GR48136450", "GR")

    def test_clean_tax_number_country_code_does_not_equal_as_country(self):
        with self.assertRaisesRegex(
            ValidationError, "VAT ID country code doesn't corespond with country"
        ):
            BillingInfo.clean_tax_number("AT48136450", "CZ")


def timeout(*args, **kwargs):
    raise requests.Timeout


class CreateOrderViewTestCase(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        request = self.factory.get("")
        middleware = SessionMiddleware(lambda x: x)
        middleware.process_request(request)
        messages = FallbackStorage(request)
        setattr(request, "_messages", messages)
        self.create_view = CreateOrderView()
        self.create_view.request = request

    def test_recalculate_order_no_connection(self):
        # VAT is right, but with no internet connection
        with no_connection():
            with patch("plans.taxation.eu.logger") as mock_logger:
                o = self.create_view.recalculate(
                    10, BillingInfo(tax_number="48136450", country="CZ")
                )
                self.assertEqual(o.tax, 21)
                mock_logger.exception.assert_called_with("TAX_ID=CZ48136450")
        message = self.create_view.request._messages._queued_messages[0].message

        # Check that the message contains the expected key parts
        # The exact exception format may vary, so we check for key components
        self.assertIn(
            "There was an error during determining validity of your VAT ID", message
        )
        self.assertIn(
            "If you think, you have european VAT ID and should not be taxed", message
        )
        self.assertIn("please try resaving billing info later", message)
        self.assertIn(
            "European VAT Information Exchange System throw following error", message
        )
        # Check for connection error indicators (format may vary)
        self.assertIn("ec.europa.eu", message)
        self.assertIn("Failed to establish a new connection", message)
        self.assertIn("Internet is disabled", message)

    @mock.patch("stdnum.eu.vat.check_vies")
    def test_recalculate_order(self, mock_check):
        mock_check.return_value = {"valid": True}
        # BE 0203.201.340 is VAT ID of Belgium national bank.
        # It is used, because national provider for VIES seems to be stable enough
        c = self.create_view
        o = c.recalculate(10, BillingInfo(tax_number="BE 0203 201 340", country="BE"))
        self.assertEqual(o.tax, None)

        o = c.recalculate(10, BillingInfo(tax_number="0203 201 340", country="BE"))
        self.assertEqual(o.tax, None)

        mock_check.return_value = {"valid": False}
        o = c.recalculate(10, BillingInfo(tax_number="1234565", country="BE"))
        self.assertEqual(o.tax, 21)

        o = c.recalculate(10, BillingInfo(tax_number="1234567", country="GR"))
        self.assertEqual(o.tax, 24)

        mock_check.return_value = {"valid": True}
        o = c.recalculate(10, BillingInfo(tax_number="090145420", country="GR"))
        self.assertEqual(o.tax, None)


class ValidatorsTestCase(TestCase):
    fixtures = ["test_django-plans_auth"]

    def test_model_count_validator(self):
        """
        We create a test model validator for User. It will raise ValidationError when QUOTA_NAME value
        will be lower than number of elements of model User.
        """

        class TestValidator(ModelCountValidator):
            code = "QUOTA_NAME"
            model = User

        validator_object = TestValidator()
        self.assertRaises(
            ValidationError, validator_object, user=None, quota_dict={"QUOTA_NAME": 1}
        )
        self.assertEqual(
            validator_object(user=None, quota_dict={"QUOTA_NAME": 2}), None
        )
        self.assertEqual(
            validator_object(user=None, quota_dict={"QUOTA_NAME": 3}), None
        )

        #   TODO: FIX this test not to use Pricing for testing  ModelAttributeValidator
        # def test_model_attribute_validator(self):
        #     """
        #     We create a test attribute validator which will validate if Pricing objects has a specific value set.
        #     """
        #
        #     class TestValidator(ModelAttributeValidator):
        #         code = 'QUOTA_NAME'
        #         attribute = 'period'
        #         model = Pricing
        #
        #     validator_object = TestValidator()
        #     self.assertRaises(ValidationError, validator_object, user=None, quota_dict={'QUOTA_NAME': 360})
        #     self.assertEqual(validator_object(user=None, quota_dict={'QUOTA_NAME': 365}), None)


class BillingInfoViewTestCase(TestCase):
    fixtures = ["test_django-plans_auth"]

    def setUp(self):
        self.user = User.objects.create_user("foo", "myemail@test.com", "bar")
        self.client.login(username="foo", password="bar")

    @override_settings(
        PLANS_GET_COUNTRY_FROM_IP=True,
        PLANS_DEFAULT_COUNTRY="PL",
    )
    def test_default_country_set(self):
        """
        Test, that default country is PL
        """
        response = self.client.get(reverse("billing_info"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, '<option value="PL" selected>Poland</option>', html=True
        )

    @override_settings(
        PLANS_DEFAULT_COUNTRY="PL",
    )
    def test_default_country_set_no_ip(self):
        """
        Test, that default country is PL
        """
        response = self.client.get(reverse("billing_info"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, '<option value="PL" selected>Poland</option>', html=True
        )

    @override_settings(PLANS_GET_COUNTRY_FROM_IP=True)
    def test_default_country_unset(self):
        """
        Test, that default country is None
        """
        response = self.client.get(reverse("billing_info"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, '<option value="" selected>---------</option>', html=True
        )

    @override_settings(PLANS_GET_COUNTRY_FROM_IP=True)
    def test_default_country_by_ip(self):
        """
        Test, that default country is determined by German IP
        """

        response = self.client.get(
            reverse("billing_info"), HTTP_X_FORWARDED_FOR="85.214.132.117"
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, '<option value="DE" selected>Germany</option>', html=True
        )

        response = self.client.get(
            reverse("billing_info"), REMOTE_ADDR="85.214.132.117"
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, '<option value="DE" selected>Germany</option>', html=True
        )

    def test_default_country_by_ip_no_settings(self):
        """
        Test, that default country is not determined
        """

        response = self.client.get(
            reverse("billing_info"), HTTP_X_FORWARDED_FOR="85.214.132.117"
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, '<option value="" selected>---------</option>', html=True
        )

    def test_billing_info(self):
        """
        Test, BillingInfoCreateOrUpdateView and BillingInfoDeleteView views
        """
        # Test get does not contain delete button
        response = self.client.get(reverse("billing_info"))
        self.assertNotContains(
            response,
            '<a class="btn btn-danger" href="/plan/billing/delete/">Delete</a>',
            html=True,
        )

        # Test create
        parameters = {
            "country": "GR",
            "tax_number": "GR104594676",
            "name": "bar",
            "street": "baz",
            "city": "bay",
            "zipcode": "bax",
        }
        response = self.client.post(
            reverse("billing_info") + "?next=/plan/pricing/", parameters
        )
        self.assertRedirects(
            response,
            "/plan/pricing/",
            status_code=302,
            target_status_code=200,
            fetch_redirect_response=True,
        )
        self.assertEqual(self.user.billinginfo.tax_number, "EL104594676")

        # Test get contains delete button
        response = self.client.get(reverse("billing_info"))
        self.assertContains(
            response,
            '<a class="btn btn-danger" href="/plan/billing/delete/">Delete</a>',
            html=True,
        )

        # Test update
        del parameters["tax_number"]
        parameters["name"] = "foo"
        response = self.client.post(
            reverse("billing_info") + "?next=/plan/pricing/", parameters
        )
        self.user.billinginfo.refresh_from_db()
        self.assertEqual(self.user.billinginfo.name, "foo")
        self.assertEqual(self.user.billinginfo.tax_number, "")

        # Test delete
        response = self.client.post(reverse("billing_info_delete"))
        with self.assertRaises(BillingInfo.DoesNotExist):
            self.user.billinginfo.refresh_from_db()


class RecurringPlansTestCase(TestCase):
    def _armed_userplan(self, plan_price=10):
        plan = baker.make("Plan", name="Basic")
        pricing = baker.make("Pricing", period=30)
        baker.make("PlanPricing", plan=plan, pricing=pricing, price=plan_price)
        up = baker.make("UserPlan", plan=plan)
        baker.make(
            "RecurringUserPlan",
            user_plan=up,
            pricing=pricing,
            amount=plan_price,
            tax=20,
            currency="USD",
            token="old-token",
            token_verified=True,
            renewal_triggered_by=AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.TASK,
        )
        return up, pricing

    def test_set_plan_renewal_with_plan_change_order_keeps_subscription_terms(self):
        """A plan-change order (no pricing) must not overwrite an armed
        renewal's pricing and amount - only the token-related values change."""
        up, pricing = self._armed_userplan()
        change_order = baker.make(
            "Order", pricing=None, amount=7, tax=None, currency="EUR"
        )

        up.set_plan_renewal(
            order=change_order,
            renewal_triggered_by=AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.TASK,
            token="new-token",
            card_masked_number="4321",
        )

        up.recurring.refresh_from_db()
        self.assertEqual(up.recurring.pricing, pricing)
        self.assertEqual(up.recurring.amount, 10)
        self.assertEqual(up.recurring.tax, 20)
        self.assertEqual(up.recurring.currency, "USD")
        self.assertEqual(up.recurring.token, "new-token")
        self.assertEqual(up.recurring.card_masked_number, "4321")

    def test_set_plan_renewal_fresh_recurring_still_copies_the_order(self):
        """No armed renewal yet: the order's terms are the only ones known."""
        up = baker.make("UserPlan")
        order = baker.make("Order", pricing=None, amount=10)

        up.set_plan_renewal(
            order=order,
            renewal_triggered_by=AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.TASK,
        )

        self.assertEqual(up.recurring.amount, 10)
        self.assertIsNone(up.recurring.pricing)

    def test_plan_change_reprices_the_renewal_for_the_new_plan(self):
        up, pricing = self._armed_userplan(plan_price=10)
        better = baker.make("Plan", name="Pro")
        baker.make("PlanPricing", plan=better, pricing=pricing, price=25)

        up.extend_account(better, None)

        up.recurring.refresh_from_db()
        self.assertEqual(up.plan, better)
        self.assertEqual(up.recurring.pricing, pricing)
        self.assertEqual(up.recurring.amount, 25)
        self.assertEqual(up.recurring.token, "old-token")

    def test_plan_change_without_that_period_keeps_the_renewal_amount(self):
        """The new plan does not sell the period the account renews on: better
        to keep renewing on known terms than to invent a price."""
        up, pricing = self._armed_userplan(plan_price=10)
        other = baker.make("Plan", name="Yearly only")
        baker.make(
            "PlanPricing",
            plan=other,
            pricing=baker.make("Pricing", period=365),
            price=99,
        )

        up.extend_account(other, None)

        up.recurring.refresh_from_db()
        self.assertEqual(up.recurring.amount, 10)
        self.assertEqual(up.recurring.pricing, pricing)

    def test_set_plan_renewal(self):
        """Test that UserPlan.set_plan_renewal() method"""
        up = baker.make("UserPlan")
        o = baker.make("Order", amount=10)

        with warnings.catch_warnings(record=True) as caught_warnings:
            warnings.simplefilter("always")

            up.set_plan_renewal(
                order=o,
                renewal_triggered_by=AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.TASK,
                card_masked_number="1234",
            )
            self.assertEqual(up.recurring.amount, 10)
            self.assertEqual(up.recurring.card_masked_number, "1234")
            self.assertFalse(caught_warnings)
            old_id = up.recurring.id

            # test setting new values
            up.set_plan_renewal(
                order=o,
                renewal_triggered_by=AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.TASK,
            )
            self.assertEqual(up.recurring.amount, 10)
            self.assertEqual(up.recurring.card_masked_number, None)
            self.assertEqual(up.recurring.id, old_id)
            self.assertFalse(caught_warnings)

            # test renewal_triggered_by overrides has_automatic_renewal
            up.set_plan_renewal(
                order=o,
                renewal_triggered_by=AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.TASK,
                has_automatic_renewal=False,
            )
            self.assertEqual(
                up.recurring.renewal_triggered_by,
                AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.TASK,
            )
            self.assertEqual(len(caught_warnings), 1)
            caught_warning = caught_warnings.pop()
            self.assertTrue(issubclass(caught_warning.category, DeprecationWarning))
            self.assertEqual(
                str(caught_warning.message),
                "has_automatic_renewal is deprecated. Use renewal_triggered_by instead.",
            )
            up.set_plan_renewal(
                order=o,
                renewal_triggered_by=AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.USER,
                has_automatic_renewal=True,
            )
            self.assertEqual(
                up.recurring.renewal_triggered_by,
                AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.USER,
            )
            self.assertEqual(len(caught_warnings), 1)
            caught_warning = caught_warnings.pop()
            self.assertTrue(issubclass(caught_warning.category, DeprecationWarning))
            self.assertEqual(
                str(caught_warning.message),
                "has_automatic_renewal is deprecated. Use renewal_triggered_by instead.",
            )
            up.set_plan_renewal(
                order=o,
                renewal_triggered_by=AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.OTHER,
                has_automatic_renewal=True,
            )
            self.assertEqual(
                up.recurring.renewal_triggered_by,
                AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.OTHER,
            )
            self.assertEqual(len(caught_warnings), 1)
            caught_warning = caught_warnings.pop()
            self.assertTrue(issubclass(caught_warning.category, DeprecationWarning))
            self.assertEqual(
                str(caught_warning.message),
                "has_automatic_renewal is deprecated. Use renewal_triggered_by instead.",
            )

            # test deprecated backward compatibility
            up.set_plan_renewal(order=o)
            self.assertEqual(
                up.recurring.renewal_triggered_by,
                AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.TASK,
            )
            self.assertEqual(len(caught_warnings), 2)
            caught_warning = caught_warnings.pop()
            self.assertTrue(issubclass(caught_warning.category, DeprecationWarning))
            self.assertEqual(
                str(caught_warning.message),
                "renewal_triggered_by=None is deprecated. "
                "Set an AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY instead.",
            )
            caught_warning = caught_warnings.pop()
            self.assertTrue(issubclass(caught_warning.category, DeprecationWarning))
            self.assertEqual(
                str(caught_warning.message),
                "has_automatic_renewal is deprecated. Use renewal_triggered_by instead.",
            )
            up.set_plan_renewal(order=o, has_automatic_renewal=True)
            self.assertEqual(
                up.recurring.renewal_triggered_by,
                AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.TASK,
            )
            self.assertEqual(len(caught_warnings), 2)
            caught_warning = caught_warnings.pop()
            self.assertTrue(issubclass(caught_warning.category, DeprecationWarning))
            self.assertEqual(
                str(caught_warning.message),
                "renewal_triggered_by=None is deprecated. "
                "Set an AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY instead.",
            )
            caught_warning = caught_warnings.pop()
            self.assertTrue(issubclass(caught_warning.category, DeprecationWarning))
            self.assertEqual(
                str(caught_warning.message),
                "has_automatic_renewal is deprecated. Use renewal_triggered_by instead.",
            )
            up.set_plan_renewal(order=o, has_automatic_renewal=False)
            self.assertEqual(
                up.recurring.renewal_triggered_by,
                AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.USER,
            )
            self.assertEqual(len(caught_warnings), 2)
            caught_warning = caught_warnings.pop()
            self.assertTrue(issubclass(caught_warning.category, DeprecationWarning))
            self.assertEqual(
                str(caught_warning.message),
                "renewal_triggered_by=None is deprecated. "
                "Set an AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY instead.",
            )
            caught_warning = caught_warnings.pop()
            self.assertTrue(issubclass(caught_warning.category, DeprecationWarning))
            self.assertEqual(
                str(caught_warning.message),
                "has_automatic_renewal is deprecated. Use renewal_triggered_by instead.",
            )

    def test_plan_autorenew_at(self):
        """Test that UserPlan.plan_autorenew_at() method"""
        up = baker.make("UserPlan")
        self.assertEqual(up.plan_autorenew_at(), None)

    def test_plan_autorenew_at_expire(self):
        """Test that UserPlan.plan_autorenew_at() method"""
        up = baker.make("UserPlan", expire=date(2020, 1, 1))
        self.assertEqual(up.plan_autorenew_at(), date(2020, 1, 1))

    @override_settings(
        PLANS_AUTORENEW_BEFORE_DAYS=3,
        PLANS_AUTORENEW_BEFORE_HOURS=24,
    )
    def test_plan_autorenew_at_settings(self):
        """Test that UserPlan.plan_autorenew_at() method"""
        up = baker.make("UserPlan", expire=date(2020, 1, 5))
        self.assertEqual(up.plan_autorenew_at(), date(2020, 1, 1))

    def test_userplan_has_automatic_renewal(self):
        """Test UserPlan.has_automatic_renewal() method"""
        user_plan = baker.make("UserPlan")
        order = baker.make("Order", amount=10)

        with warnings.catch_warnings(record=True) as caught_warnings:
            warnings.simplefilter("always")

            user_plan.set_plan_renewal(
                order=order,
                renewal_triggered_by=AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.TASK,
                card_masked_number="1234",
            )
            self.assertEqual(user_plan.has_automatic_renewal(), False)
            self.assertFalse(caught_warnings)

            user_plan.recurring.token_verified = True
            self.assertEqual(user_plan.has_automatic_renewal(), True)
            self.assertFalse(caught_warnings)

    def test_create_new_order(self):
        rup = baker.make(
            "RecurringUserPlan",
            user_plan__user__billinginfo__country="CZ",
            amount=10,
            # currency is nullable now (None = disarmed), so baker no longer
            # invents one; an armed renewal always carries a currency.
            currency="EUR",
        )
        order = rup.create_renew_order()
        self.assertEqual(order.tax, 21)
        self.assertEqual(rup.tax, 21)

    def test_create_new_order_VIES_fault(self):
        """If VIES fails, we use last available TAX value"""
        rup = baker.make(
            "RecurringUserPlan",
            user_plan__user__billinginfo__country="CZ",
            user_plan__user__billinginfo__tax_number="CZ0123",
            amount=10,
            tax=11,
            currency="EUR",
        )
        with no_connection():
            order = rup.create_renew_order()
        self.assertEqual(order.tax, 11)

    def test_create_new_order_proforma_has_current_tax(self):
        """The proforma of a renewal carries the recalculated tax, not the stored one.

        After a VAT rate change the stored rate is stale until the first renewal."""
        rup = baker.make(
            "RecurringUserPlan",
            user_plan__user__billinginfo__country="CZ",
            amount=10,
            tax=19,
            currency="EUR",
        )
        order = rup.create_renew_order()
        proforma = order.invoice_set.get(type=Invoice.INVOICE_TYPES["PROFORMA"])
        self.assertEqual(order.tax, 21)
        self.assertEqual(proforma.tax, 21)
        self.assertEqual(proforma.total, order.total())

    def test_has_automatic_renewal(self):
        rup = baker.make("RecurringUserPlan")

        with warnings.catch_warnings(record=True) as caught_warnings:
            warnings.simplefilter("always")

            rup.renewal_triggered_by = (
                AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.USER
            )
            self.assertFalse(rup.has_automatic_renewal)
            self.assertEqual(len(caught_warnings), 1)
            caught_warning = caught_warnings.pop()
            self.assertTrue(issubclass(caught_warning.category, DeprecationWarning))
            self.assertEqual(
                str(caught_warning.message),
                "has_automatic_renewal is deprecated. Use renewal_triggered_by instead.",
            )

            rup.renewal_triggered_by = (
                AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.TASK
            )
            self.assertTrue(rup.has_automatic_renewal)
            self.assertEqual(len(caught_warnings), 1)
            caught_warning = caught_warnings.pop()
            self.assertTrue(issubclass(caught_warning.category, DeprecationWarning))
            self.assertEqual(
                str(caught_warning.message),
                "has_automatic_renewal is deprecated. Use renewal_triggered_by instead.",
            )

            rup.renewal_triggered_by = (
                AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.OTHER
            )
            self.assertTrue(rup.has_automatic_renewal)
            self.assertEqual(len(caught_warnings), 1)
            caught_warning = caught_warnings.pop()
            self.assertTrue(issubclass(caught_warning.category, DeprecationWarning))
            self.assertEqual(
                str(caught_warning.message),
                "has_automatic_renewal is deprecated. Use renewal_triggered_by instead.",
            )

            rup.has_automatic_renewal = False
            self.assertEqual(
                rup.renewal_triggered_by,
                AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.USER,
            )
            self.assertEqual(len(caught_warnings), 1)
            caught_warning = caught_warnings.pop()
            self.assertTrue(issubclass(caught_warning.category, DeprecationWarning))
            self.assertEqual(
                str(caught_warning.message),
                "has_automatic_renewal is deprecated. Use renewal_triggered_by instead.",
            )

            rup.has_automatic_renewal = True
            self.assertEqual(
                rup.renewal_triggered_by,
                AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.TASK,
            )
            self.assertEqual(len(caught_warnings), 1)
            caught_warning = caught_warnings.pop()
            self.assertTrue(issubclass(caught_warning.category, DeprecationWarning))
            self.assertEqual(
                str(caught_warning.message),
                "has_automatic_renewal is deprecated. Use renewal_triggered_by instead.",
            )

            del rup.has_automatic_renewal
            self.assertEqual(
                rup.renewal_triggered_by,
                AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.USER,
            )
            self.assertEqual(len(caught_warnings), 1)
            caught_warning = caught_warnings.pop()
            self.assertTrue(issubclass(caught_warning.category, DeprecationWarning))
            self.assertEqual(
                str(caught_warning.message),
                "has_automatic_renewal is deprecated. Use renewal_triggered_by instead.",
            )


class AdminActionsTestCase(TestCase):
    fixtures = ["initial_plan", "test_django-plans_auth", "test_django-plans_plans"]

    def setUp(self):
        self.user = User.objects.get(username="test1")
        self.plan_pricing = PlanPricing.objects.first()
        self.modeladmin = OrderAdmin(Order, admin_site)
        self.request = RequestFactory().get("/")

    def test_make_order_invoice_not_completed(self):
        """
        Test that make_order_invoice admin action doesn't create invoice for not completed order
        and sends a message to user.
        """
        order = Order.objects.create(
            user=self.user,
            pricing=self.plan_pricing.pricing,
            amount=100,
            plan=self.plan_pricing.plan,
            completed=None,
        )
        self.assertEqual(
            Invoice.objects.filter(
                order=order, type=Invoice.INVOICE_TYPES.INVOICE
            ).count(),
            0,
        )

        queryset = Order.objects.filter(pk=order.pk)

        self.modeladmin.message_user = mock.Mock()
        make_order_invoice(self.modeladmin, self.request, queryset)

        self.assertEqual(
            Invoice.objects.filter(
                order=order, type=Invoice.INVOICE_TYPES.INVOICE
            ).count(),
            0,
        )
        self.modeladmin.message_user.assert_called_with(
            self.request,
            f"Order {order.id} is has no completed date, cannot create invoice.",
            level="ERROR",
        )


class TasksTestCase(TestCase):
    def setUp(self):
        self.user = baker.make("User", email="foo@bar.cz", username="foo bar")

    def test_expire_account_task(self):
        order = baker.make("Order", amount=10)
        userplan = baker.make("UserPlan", user=self.user)
        userplan.expire = localdate() - timedelta(days=1)
        userplan.active = True

        # If the automatic renewal didn't go through, even automatic renewal plans has to go
        userplan.set_plan_renewal(
            order=order,
            renewal_triggered_by=AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.TASK,
            card_masked_number="1234",
        )

        userplan.save()
        tasks.expire_account()

        userplan.refresh_from_db()
        self.assertEqual(userplan.active, False)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(
            mail.outbox[0].subject, "Your account foo bar has just expired"
        )

    @override_settings(PLANS_EXPIRATION_REMIND=[3])
    def test_expire_account_task_notify(self):
        order = baker.make("Order", amount=10)
        userplan = baker.make("UserPlan", user=self.user)
        userplan.expire = localdate() + timedelta(days=3)
        userplan.active = True

        # If the automatic renewal didn't go through, even automatic renewal plans has to go
        userplan.set_plan_renewal(
            order=order,
            renewal_triggered_by=AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.TASK,
            card_masked_number="1234",
        )

        userplan.save()
        tasks.expire_account()

        userplan.refresh_from_db()
        self.assertEqual(userplan.active, True)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(
            mail.outbox[0].subject,
            "Your account foo bar will expire in 3 days",
        )


class TimezoneConsistencyTestCase(TestCase):
    """Regression tests for the business-date clock.

    Two wrong clocks have shipped historically: date.today() (the server's
    system-local date, fixed in 2.1.5) and timezone.localdate() (the UTC
    date, wrong for any active time zone with an offset -- issue #236). The
    correct clock is timezone.localdate(), the date in the active time zone;
    plans/tests/test_business_dates.py pins its behavior at a real UTC/local
    boundary.

    These tests mock localdate() to return a date far from today. If the
    code regressed to either wrong clock, it would return the actual current
    date and the assertions would fail.
    """

    @patch("plans.base.models.localdate", return_value=date(2020, 1, 15))
    def test_is_expired_uses_localdate(self, mock_localdate):
        up = baker.make("UserPlan", expire=date(2020, 1, 15))
        self.assertFalse(up.is_expired())
        up.expire = date(2020, 1, 14)
        self.assertTrue(up.is_expired())

    @patch("plans.base.models.localdate", return_value=date(2020, 1, 15))
    def test_days_left_uses_localdate(self, mock_localdate):
        up = baker.make("UserPlan", expire=date(2020, 1, 25))
        self.assertEqual(up.days_left(), 10)

    @patch("plans.base.models.localdate", return_value=date(2020, 1, 15))
    def test_get_plan_extended_from_uses_localdate(self, mock_localdate):
        plan = baker.make("Plan")
        pricing = baker.make("Pricing", period=30)
        baker.make("PlanPricing", plan=plan, pricing=pricing, price=Decimal("10.00"))
        up = baker.make("UserPlan", plan=plan, expire=date(2020, 1, 10))
        extended_from = up.get_plan_extended_from(plan)
        self.assertEqual(extended_from, date(2020, 1, 15))

    @override_settings(PLANS_SEND_EMAILS_PLAN_EXTENDED=False)
    @patch("plans.base.models.localdate", return_value=date(2020, 1, 15))
    def test_extend_account_uses_localdate(self, mock_localdate):
        plan = baker.make("Plan")
        pricing = baker.make("Pricing", period=30)
        baker.make("PlanPricing", plan=plan, pricing=pricing, price=Decimal("10.00"))
        up = baker.make("UserPlan", plan=plan, expire=date(2020, 1, 10), active=False)
        up.extend_account(plan, pricing)
        self.assertEqual(up.expire, date(2020, 2, 14))
