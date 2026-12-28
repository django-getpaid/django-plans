from __future__ import unicode_literals

import logging
import re
import warnings
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

import stdnum.eu.vat
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import models, transaction

from plans import utils

try:
    from django.contrib.sites.models import Site
except RuntimeError:
    Site = None
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.template import Context
from django.template.base import Template
from django.urls import reverse
from django.utils import translation
from django.utils.timezone import localdate, now
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy
from django_countries.fields import CountryField
from ordered_model.models import OrderedModel
from sequences import get_next_value
from swapper import load_model

from plans.contrib import get_user_language, send_template_email
from plans.enumeration import Enumeration
from plans.importer import import_name
from plans.signals import (
    account_activated,
    account_change_plan,
    account_deactivated,
    account_expired,
    order_completed,
)
from plans.taxation.eu import EUTaxationPolicy
from plans.utils import (
    country_code_transform,
    get_country_code,
    get_currency,
    slot_open_day_delta,
)
from plans.validators import plan_validation

accounts_logger = logging.getLogger("accounts")


class BaseMixin(models.Model):
    created = models.DateTimeField(
        _("created"), db_index=True, auto_now_add=True, null=True
    )
    updated_at = models.DateTimeField(auto_now=True, null=True)

    class Meta:
        abstract = True

    @classmethod
    def get_concrete_model(cls):
        return load_model("plans", cls.__name__.replace("Abstract", ""))


class AbstractPlan(BaseMixin, OrderedModel):
    """
    Single plan defined in the system. A plan can customized (referred to user) which means
    that only this user can purchase this plan and have it selected.

    Plan also can be visible and available. Plan is displayed on the list of currently available plans
    for user if it is visible. User cannot change plan to a plan that is not visible. Available means
    that user can buy a plan. If plan is not visible but still available it means that user which
    is using this plan already will be able to extend this plan again. If plan is not visible and not
    available, he will be forced then to change plan next time he extends an account.
    """

    name = models.CharField(_("name"), max_length=100)
    slug = models.SlugField(_("slug"), max_length=100, unique=True)
    description = models.TextField(_("description"), blank=True)
    default = models.BooleanField(
        help_text=_('Both "Unknown" and "No" means that the plan is not default'),
        default=None,
        db_index=True,
        unique=True,
        null=True,
    )
    available = models.BooleanField(
        _("available"),
        default=False,
        db_index=True,
        help_text=_("Is still available for purchase"),
    )
    visible = models.BooleanField(
        _("visible"),
        default=True,
        db_index=True,
        help_text=_("Is visible in current offer"),
    )
    customized = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        verbose_name=_("customized"),
        on_delete=models.CASCADE,
    )
    quotas = models.ManyToManyField("Quota", through="PlanQuota")
    url = models.URLField(
        max_length=200,
        blank=True,
        help_text=_(
            "Optional link to page with more information (for clickable pricing table headers)"
        ),
    )

    class Meta:
        abstract = True
        ordering = ("order",)
        verbose_name = _("Plan")
        verbose_name_plural = _("Plans")

    def save(self, *args, **kwargs):
        # ``default`` is unique-nullable: True at most once, and False means
        # the same as NULL ("Unknown") per the field's help_text -- but two
        # stored Falses violate the unique constraint with a bare
        # IntegrityError (issue #97). Normalize so False is never stored.
        if self.default is False:
            self.default = None
        return super().save(*args, **kwargs)

    @classmethod
    def get_default_plan(cls):
        try:
            return_value = cls.objects.get(default=True)
        except cls.DoesNotExist:
            return_value = None
        return return_value

    @classmethod
    def get_current_plan(cls, user):
        """Get current plan for user. If userplan is expired, get default plan"""
        if (
            not user
            or user.is_anonymous
            or not hasattr(user, "userplan")
            or user.userplan.is_expired()
        ):
            default_plan = cls.get_default_plan()
            if default_plan is None or not default_plan.is_free():
                raise ValidationError(_("User plan has expired"))
            return default_plan
        return user.userplan.plan

    def __str__(self):
        return self.name

    def get_quota_dict(self):
        return dict(self.planquota_set.values_list("quota__codename", "value"))

    def is_free(self):
        return self.planpricing_set.count() == 0

    is_free.boolean = True


class AbstractBillingInfo(BaseMixin, models.Model):
    """
    Stores customer billing data needed to issue an invoice
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, verbose_name=_("user"), on_delete=models.CASCADE
    )
    tax_number = models.CharField(
        _("VAT ID"), max_length=200, blank=True, db_index=True
    )
    name = models.CharField(_("name"), max_length=200, db_index=True)
    street = models.CharField(_("street"), max_length=200)
    zipcode = models.CharField(_("zip code"), max_length=200)
    city = models.CharField(_("city"), max_length=200)
    country = CountryField(_("country"))
    shipping_name = models.CharField(
        _("name (shipping)"), max_length=200, blank=True, help_text=_("optional")
    )
    shipping_street = models.CharField(
        _("street (shipping)"), max_length=200, blank=True, help_text=_("optional")
    )
    shipping_zipcode = models.CharField(
        _("zip code (shipping)"), max_length=200, blank=True, help_text=_("optional")
    )
    shipping_city = models.CharField(
        _("city (shipping)"), max_length=200, blank=True, help_text=_("optional")
    )

    class Meta:
        abstract = True
        verbose_name = _("Billing info")
        verbose_name_plural = _("Billing infos")

    @staticmethod
    def get_full_tax_number(tax_number, country):
        number = tax_number
        if tax_number.startswith(country):
            number = tax_number[len(country) :]
        return country_code_transform(country) + number

    @staticmethod
    def clean_tax_number(tax_number, country):
        tax_number = re.sub(r"[^A-Z0-9]", "", tax_number.upper())

        country_str = tax_number[: len(country)]
        if country_str == country_code_transform(country):
            country = country_code_transform(country)

        if country_str.isalpha() and country_str != country:
            raise ValidationError(
                _("VAT ID country code doesn't corespond with country")
            )

        if tax_number and country:
            if country.lower() in stdnum.eu.vat.MEMBER_STATES:
                full_number = (
                    AbstractBillingInfo.get_concrete_model().get_full_tax_number(
                        tax_number, country
                    )
                )
                try:
                    return stdnum.eu.vat.validate(full_number)
                except stdnum.exceptions.ValidationError as e:
                    raise ValidationError(_(f"VAT ID is not correct: {e.message}"))

            return tax_number
        else:
            return ""


class AbstractUserPlan(BaseMixin, models.Model):
    """
    Currently selected plan for user account.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, verbose_name=_("user"), on_delete=models.CASCADE
    )
    plan = models.ForeignKey("Plan", verbose_name=_("plan"), on_delete=models.CASCADE)
    expire = models.DateField(
        _("expire"), default=None, blank=True, null=True, db_index=True
    )
    active = models.BooleanField(_("active"), default=True, db_index=True)

    class Meta:
        abstract = True
        verbose_name = _("User plan")
        verbose_name_plural = _("Users plans")

    def __str__(self):
        return "%s [%s]" % (self.user, self.plan)

    def is_active(self):
        return self.active

    def is_expired(self):
        if self.expire is None:
            return False
        else:
            return self.expire < localdate()

    def days_left(self):
        if self.expire is None:
            return None
        else:
            return (self.expire - localdate()).days

    def clean_activation(self):
        errors = plan_validation(self.user)
        if not errors["required_to_activate"]:
            plan_validation(self.user, on_activation=True)
            self.activate()
        else:
            self.deactivate()
        return errors

    def activate(self):
        if not self.active:
            self.active = True
            self.save()
            account_activated.send(sender=self, user=self.user)

    def deactivate(self):
        if self.active:
            self.active = False
            self.save()
            account_deactivated.send(sender=self, user=self.user)

    def initialize(self):
        """
        Set up user plan for first use
        """
        if not self.is_active():
            # Plans without pricings don't need to expire
            if self.expire is None and self.plan.planpricing_set.count():
                self.expire = now() + timedelta(
                    days=getattr(settings, "PLANS_DEFAULT_GRACE_PERIOD", 30)
                )
            self.activate()  # this will call self.save()

    def get_plan_extended_from(self, plan):
        if plan.is_free():
            return None
        if not self.is_expired() and self.expire is not None and self.plan == plan:
            return self.expire
        return localdate()

    def has_automatic_renewal(self):
        return (
            hasattr(self, "recurring")
            and self.recurring.renewal_triggered_by
            != self.recurring.RENEWAL_TRIGGERED_BY.USER
            and self.recurring.token_verified
        )

    def get_plan_extended_until(self, plan, pricing):
        if plan.is_free():
            return None
        if pricing is None:
            return self.expire
        return self.get_plan_extended_from(plan) + timedelta(days=pricing.period)

    def get_plan_reduced_until(self, pricing):
        if self.expire is None:
            return self.expire
        if pricing is None:
            return self.expire
        return self.expire - timedelta(days=pricing.period)

    def plan_autorenew_at(self):
        """
        Helper function which calculates when the plan autorenewal will occur

        With ``PLANS_AUTORENEW_SCHEDULE`` it is the day of the next attempt the
        renewal task will make, like the task does: a slot opens
        ``slot_open_day_delta`` days before the expiration date and fires unless
        an attempt was already made on or after that day, at most
        ``PLANS_AUTORENEW_MAX_DAYS_AFTER_EXPIRY`` after it opened; a slot that
        opened without firing is taken by the next run, today. None when no
        attempt is left.
        """
        schedule = getattr(settings, "PLANS_AUTORENEW_SCHEDULE", None)
        if self.expire and schedule is not None:
            max_renew_after = getattr(
                settings, "PLANS_AUTORENEW_MAX_DAYS_AFTER_EXPIRY", timedelta(days=30)
            )
            recurring = getattr(self, "recurring", None)
            last_attempt = recurring and recurring.last_renewal_attempt
            last_attempt_day = last_attempt and localdate(last_attempt)
            today = localdate()
            unfired_slots = [
                slot
                for slot in (
                    self.expire - timedelta(days=slot_open_day_delta(offset))
                    for offset in schedule
                )
                if (last_attempt_day is None or last_attempt_day < slot)
                and today <= slot + max_renew_after
            ]
            if not unfired_slots:
                return None
            return max(min(unfired_slots), today)
        if self.expire:
            plans_autorenew_before_days = getattr(
                settings, "PLANS_AUTORENEW_BEFORE_DAYS", 0
            )
            plans_autorenew_before_hours = getattr(
                settings, "PLANS_AUTORENEW_BEFORE_HOURS", 0
            )
            return self.expire - timedelta(
                days=plans_autorenew_before_days, hours=plans_autorenew_before_hours
            )

    def set_plan_renewal(
        self,
        order,
        # TODO: has_automatic_renewal deprecated. Remove in the next major release.
        has_automatic_renewal=None,
        # TODO: renewal_triggered_by=None deprecated. Set to TASK in the next major release.
        renewal_triggered_by=None,
        **kwargs,
    ):
        """
        Creates or updates plan renewal information for this userplan with given order
        """
        if not hasattr(self, "recurring"):
            self.recurring = AbstractRecurringUserPlan.get_concrete_model()()

        if has_automatic_renewal is None and renewal_triggered_by is None:
            has_automatic_renewal = True
        if has_automatic_renewal is not None:
            warnings.warn(
                "has_automatic_renewal is deprecated. Use renewal_triggered_by instead.",
                DeprecationWarning,
            )
        if renewal_triggered_by is None:
            warnings.warn(
                "renewal_triggered_by=None is deprecated. "
                "Set an AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY instead.",
                DeprecationWarning,
            )
            renewal_triggered_by = (
                self.recurring.RENEWAL_TRIGGERED_BY.TASK
                if has_automatic_renewal
                else self.recurring.RENEWAL_TRIGGERED_BY.USER
            )

        # A plan-change order carries no pricing (see ``extend_account``): it
        # changes the plan, not how the account renews. Copying its fields
        # would leave an armed renewal with ``pricing=None`` and the one-off
        # difference as its amount - a subscription that renews nothing.
        # Keep the subscription's own terms and only take the token-related
        # values the caller passes in ``kwargs``.
        keep_terms = order.pricing is None and self.recurring.pricing_id is not None
        if keep_terms:
            terms = {
                "pricing": self.recurring.pricing,
                "amount": self.recurring.amount,
                "tax": self.recurring.tax,
                "currency": self.recurring.currency,
            }

        # Erase values of all fields
        # We don't want to mix the old and new values
        self.recurring.set_all_fields_default()

        # Set new values
        self.recurring.user_plan = self
        if keep_terms:
            for field, value in terms.items():
                setattr(self.recurring, field, value)
        else:
            self.recurring.pricing = order.pricing
            self.recurring.amount = order.amount
            self.recurring.tax = order.tax
            self.recurring.currency = order.currency
        self.recurring.renewal_triggered_by = renewal_triggered_by
        for k, v in kwargs.items():
            setattr(self.recurring, k, v)
        self.recurring.save()
        return self.recurring

    def _reprice_recurring_for_plan(self, plan):
        """Point an armed renewal at ``plan``'s price for the period it renews on.

        A plan change keeps the billing period (the ``Pricing`` row) and only
        swaps the plan, so the renewal must bill the new plan's ``PlanPricing``
        for that same period from now on. Without this the account kept
        renewing at the price of the plan it left. Nothing is done when the
        new plan does not sell that period; the ``account_change_plan``
        signal fires right after and lets projects apply their own policy.
        """
        recurring = getattr(self, "recurring", None)
        if recurring is None or recurring.pricing_id is None:
            return
        plan_pricing = plan.planpricing_set.filter(pricing=recurring.pricing).first()
        if plan_pricing is None:
            accounts_logger.warning(
                "Plan '%s' [id=%d] has no pricing for period %s; renewal of "
                "user '%s' [id=%d] keeps its previous amount",
                plan,
                plan.pk,
                recurring.pricing,
                self.user,
                self.user.pk,
            )
            return
        recurring.amount = plan_pricing.price
        recurring.save(update_fields=["amount"])

    def extend_account(self, plan, pricing):
        """
        Manages extending account after plan or pricing order
        :param plan:
        :param pricing: if pricing is None then account will be only upgraded
        :return:
        """

        status = False  # flag; if extending account was successful?
        expire = self.get_plan_extended_until(plan, pricing)
        if pricing is None:
            # Process a plan change request (downgrade or upgrade)
            # No account activation or extending at this point
            self.plan = plan

            if self.expire is not None and not plan.planpricing_set.count():
                # Assume no expiry date for plans without pricing.
                self.expire = None

            self.save()
            self._reprice_recurring_for_plan(plan)
            account_change_plan.send(sender=self, user=self.user)
            if getattr(settings, "PLANS_SEND_EMAILS_PLAN_CHANGED", True):
                mail_context = {"user": self.user, "userplan": self, "plan": plan}
                send_template_email(
                    [self.user.email],
                    "mail/change_plan_title.txt",
                    "mail/change_plan_body.txt",
                    mail_context,
                    get_user_language(self.user),
                )
            accounts_logger.info(
                "Account '%s' [id=%d] plan changed to '%s' [id=%d]"
                % (self.user, self.user.pk, plan, plan.pk)
            )
            status = True
        else:
            # Processing standard account extending procedure
            if self.plan == plan:
                status = True
            else:
                # This should not ever happen (as this case should be managed by plan change request)
                # but just in case we consider a case when user has a different plan
                if not self.plan.is_free() and self.expire is None:
                    status = True
                elif not self.plan.is_free() and self.expire > localdate():
                    status = False
                    # Reached by a paid order for another plan while this one is
                    # still running: the payment is kept and nothing is extended,
                    # so someone has to refund it.
                    accounts_logger.error(
                        "Account '%s' [id=%d] plan NOT changed to '%s' [id=%d]: "
                        "the paid order extends nothing"
                        % (self.user, self.user.pk, plan, plan.pk)
                    )
                else:
                    status = True
                    account_change_plan.send(sender=self, user=self.user)
                    self.plan = plan

            if status:
                self.expire = expire
                self.save()
                accounts_logger.info(
                    "Account '%s' [id=%d] has been extended by %d days using plan '%s' [id=%d]"
                    % (self.user, self.user.pk, pricing.period, plan, plan.pk)
                )
                if getattr(settings, "PLANS_SEND_EMAILS_PLAN_EXTENDED", True):
                    mail_context = {
                        "user": self.user,
                        "userplan": self,
                        "plan": plan,
                        "pricing": pricing,
                    }
                    send_template_email(
                        [self.user.email],
                        "mail/extend_account_title.txt",
                        "mail/extend_account_body.txt",
                        mail_context,
                        get_user_language(self.user),
                    )

        if status:
            self.clean_activation()

        return status

    def _shift_orders_stacked_after(self, order, expire_before_reduction):
        """Slide later stacked orders' windows back after a mid-chain refund.

        Returning an order rewinds ``expire``, but completed orders stacked
        on top of the returned one still describe the pre-refund timeline:
        their ``plan_extended_from``/``plan_extended_until`` cover days the
        user no longer owns. Those dates are load-bearing - host apps
        schedule period-based processing (e.g. creator revenue distribution)
        by them, and ``expire`` should equal the last completed order's
        ``plan_extended_until``. Shift each later order's window back by
        exactly the delta the refund removed from ``expire``. Durations are
        preserved, so ``return_order``'s from/until sanity check still holds
        if a later order is refunded afterwards.
        """
        if order is None or order.plan_extended_until is None:
            return
        if expire_before_reduction is None or self.expire is None:
            return
        delta = expire_before_reduction - self.expire
        if delta <= timedelta(0):
            return
        later_orders = (
            order.__class__.objects.filter(
                user=self.user,
                status=order.STATUS.COMPLETED,
                plan_extended_from__gte=order.plan_extended_until,
            )
            .exclude(pk=order.pk)
            .exclude(plan_extended_until=None)
        )
        for later_order in later_orders:
            # It built on the returned order: without it, it would have found
            # the plan as the returned order did, and its own refund must
            # restore that (a lapsed date the delta may not reach back to).
            built_on_returned = (
                later_order.userplan_expire_before == order.plan_extended_until
                and order.userplan_expire_before is not None
            )
            later_order.plan_extended_from -= delta
            later_order.plan_extended_until -= delta
            update_fields = ["plan_extended_from", "plan_extended_until"]
            if (
                built_on_returned
                and order.userplan_expire_before <= later_order.plan_extended_from
            ):
                later_order.userplan_expire_before = order.userplan_expire_before
                update_fields.append("userplan_expire_before")
            # reduce_account rewinds by until - expire_before; shifting only
            # the window would make the later order's own refund rewind less.
            elif later_order.userplan_expire_before is not None:
                later_order.userplan_expire_before -= delta
                update_fields.append("userplan_expire_before")
            later_order.save(update_fields=update_fields)

    def reduce_account(self, pricing, order=None):
        """
        Manages reducing account after returning an order

        :param pricing: if pricing is None then nothing is changed
        :param order: the order being returned. If provided and the order
            carries a UserPlan snapshot (taken in ``complete_order`` before
            ``extend_account`` ran), ``expire`` is rewound by the exact
            number of days the extension added rather than by
            ``pricing.period``. This makes refund symmetric with extension
            even when the plan was expired (or had ``expire=None``) at
            completion time, where ``extend_account`` advances ``expire``
            by more than ``pricing.period`` days. When the order is fully
            unwound out of an ``expire=None`` pre-order state, the snapshot
            ``plan`` is also restored so a refunded first purchase doesn't
            leave the user on a paid plan with ``expire=None``.

            When something later extends past the returned order,
            ``expire`` is rewound by ``pricing.period`` only: lapsed days
            before the returned order were never paid for. A later order
            that built on the returned one takes over its
            ``userplan_expire_before``.

            Completed orders stacked after the returned one get their
            ``plan_extended_from``/``plan_extended_until`` shifted back by
            the same delta the refund removed from ``expire``, so their
            windows keep describing the days they actually cover (see
            ``_shift_orders_stacked_after``).

            For backward compatibility with orders completed before the
            snapshot fields existed (and for callers that don't have an
            order, like tests of the raw API), ``order=None`` keeps the
            legacy ``expire -= pricing.period`` behaviour.
        :return:
        """
        if pricing is None:
            return
        expire_before_reduction = self.expire
        if order is not None and order.userplan_active_before is not None:
            # Snapshot path: rewind by the actual extension delta so the
            # refund is symmetric with what extend_account did, even when
            # the plan was expired (or had expire=None) at completion time.
            if order.userplan_expire_before is None:
                # Order extended out of ``expire=None``. Its ledger
                # contribution is exactly ``pricing.period`` days
                # (``plan_extended_until - plan_extended_from``). If a
                # later order has extended past ``plan_extended_until``,
                # this order's contribution is still inside the user's
                # current expire - subtract pricing.period and keep the
                # rest. Otherwise no later extension is in effect, so we
                # restore expire to None (the pre-order state).
                if (
                    self.expire is not None
                    and order.plan_extended_until is not None
                    and self.expire > order.plan_extended_until
                ):
                    self.expire = self.expire - timedelta(days=pricing.period)
                else:
                    # Full unwind back to the pre-order state. The user had
                    # no expiry before this order, so they owned no paid
                    # subscription time - restore both expire (None) and the
                    # plan they were on before (typically the free/default
                    # plan). extend_account changed ``plan`` on completion;
                    # without reverting it here a refunded first purchase
                    # leaves the user on a paid plan with expire=None, an
                    # internally inconsistent state. Guarded on the snapshot
                    # being present so legacy orders keep their plan.
                    self.expire = None
                    if order.userplan_plan_before_id is not None:
                        self.plan = order.userplan_plan_before
            elif order.plan_extended_until is not None and self.expire is not None:
                if self.expire > order.plan_extended_until:
                    # Something later extends past this order. Take back
                    # only its own window: lapsed days before it were never
                    # paid for, and taking them too would cut into the later
                    # extension.
                    extension_days = pricing.period
                else:
                    # Standard snapshot path: rewind by the actual extension
                    # delta. Equals pricing.period for continuation orders,
                    # is larger for fresh-start orders that extended out of
                    # an expired (but non-None) state.
                    extension_days = (
                        order.plan_extended_until - order.userplan_expire_before
                    ).days
                self.expire = self.expire - timedelta(days=extension_days)
            else:
                # plan_extended_until missing or current expire missing -
                # nothing safe to compute, fall back to legacy subtraction.
                self.expire = self.get_plan_reduced_until(pricing)
            # Derive active from the resulting expire: a refund must not
            # deactivate a user whose later orders still reach into the
            # future. When we end up with expire=None we have no signal
            # from the date and fall back to the snapshot - that's the
            # pre-order state, which is the right answer because expire
            # being None means no later order has extended either.
            # ``>=`` matches ``is_expired``: a plan expiring today is
            # still active for today.
            if self.expire is None:
                self.active = order.userplan_active_before
            else:
                self.active = self.expire >= localdate()
            self.save()
            self._shift_orders_stacked_after(order, expire_before_reduction)
            return
        self.expire = self.get_plan_reduced_until(pricing)
        self.save()
        self._shift_orders_stacked_after(order, expire_before_reduction)

    def expire_account(self):
        """manages account expiration"""

        self.deactivate()

        accounts_logger.info(
            "Account '%s' [id=%d] has expired" % (self.user, self.user.pk)
        )

        mail_context = {"user": self.user, "userplan": self}
        send_template_email(
            [self.user.email],
            "mail/expired_account_title.txt",
            "mail/expired_account_body.txt",
            mail_context,
            get_user_language(self.user),
        )

        account_expired.send(sender=self, user=self.user)

    def remind_expire_soon(self):
        """reminds about soon account expiration"""

        mail_context = {"user": self.user, "userplan": self, "days": self.days_left()}
        send_template_email(
            [self.user.email],
            "mail/remind_expire_title.txt",
            "mail/remind_expire_body.txt",
            mail_context,
            get_user_language(self.user),
        )

    @classmethod
    def create_for_user(cls, user):
        default_plan = AbstractPlan.get_concrete_model().get_default_plan()
        if default_plan is not None:
            UserPlan = AbstractUserPlan.get_concrete_model()
            return UserPlan.objects.create(
                user=user,
                plan=default_plan,
                active=False,
                expire=None,
            )

    @classmethod
    def create_for_users_without_plan(cls):
        userplans = get_user_model().objects.filter(userplan=None)
        for user in userplans:
            AbstractUserPlan.get_concrete_model().create_for_user(user)
        return userplans

    def get_current_plan(self):
        """Tiny helper, very usefull in templates"""
        return AbstractPlan.get_concrete_model().get_current_plan(self.user)


class AbstractRecurringUserPlan(BaseMixin, models.Model):
    """
    OneToOne model associated with UserPlan that stores information about the plan recurrence.
    More about recurring payments in docs.
    """

    RENEWAL_TRIGGERED_BY = Enumeration(
        [
            (1, "OTHER", pgettext_lazy("Renewal triggered by", "other")),
            (2, "USER", pgettext_lazy("Renewal triggered by", "user")),
            (3, "TASK", pgettext_lazy("Renewal triggered by", "task")),
        ]
    )

    user_plan = models.OneToOneField(
        "UserPlan", on_delete=models.CASCADE, related_name="recurring"
    )
    token = models.CharField(
        _("recurring token"),
        help_text=_(
            "Token, that will be used for payment renewal. Depends on used payment provider"
        ),
        max_length=255,
        default=None,
        null=True,
        blank=True,
    )
    payment_provider = models.CharField(
        _("payment provider"),
        help_text=_("Provider, that will be used for payment renewal"),
        max_length=255,
        default=None,
        null=True,
        blank=True,
    )
    pricing = models.ForeignKey(
        "Pricing",
        help_text=_("Recurring pricing"),
        default=None,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
    )
    amount = models.DecimalField(
        _("amount"),
        max_digits=7,
        decimal_places=2,
        db_index=True,
        null=True,
        blank=True,
    )
    tax = models.DecimalField(
        _("tax"), max_digits=4, decimal_places=2, db_index=True, null=True, blank=True
    )  # Tax=None is when tax is not applicable
    # Nullable so ``set_all_fields_default`` can be persisted standalone
    # (a disarmed renewal has no currency). No ``default=None``: an
    # unspecified currency keeps storing "" as it always has.
    currency = models.CharField(_("currency"), max_length=3, null=True, blank=True)
    renewal_triggered_by = models.IntegerField(
        _("renewal triggered by"),
        choices=RENEWAL_TRIGGERED_BY,
        help_text=_(
            "The source of the associated plan's renewal (USER = user-initiated renewal, "
            "TASK = autorenew_account-task-initiated renewal, OTHER = renewal is triggered using another mechanism)."
        ),
        default=RENEWAL_TRIGGERED_BY.USER,
        db_index=True,
    )
    # A backup of the old has_automatic_renewal field to support data migration to the new renewal_triggered_by field.
    # Do not make any other modifications to the field in order to let user's auto-migrations detect the renaming.
    # TODO: _has_automatic_renewal_backup_deprecated deprecated. Remove in the next major release.
    _has_automatic_renewal_backup_deprecated = models.BooleanField(
        _("has automatic plan renewal"),
        help_text=_(
            "Automatic renewal is enabled for associated plan. "
            "If False, the plan renewal can be still initiated by user.",
        ),
        db_column="has_automatic_renewal",
        default=False,
    )
    token_verified = models.BooleanField(
        _("token has been verified by payment"),
        help_text=_(
            "The recurring token has been verified by at least one payment to be working.",
        ),
        default=False,
    )
    card_expire_year = models.IntegerField(null=True, blank=True)
    card_expire_month = models.IntegerField(null=True, blank=True)
    card_masked_number = models.CharField(null=True, blank=True, max_length=255)
    last_renewal_attempt = models.DateTimeField(
        _("last renewal attempt"), null=True, blank=True
    )

    class Meta:
        abstract = True

    # TODO: has_automatic_renewal deprecated. Remove in the next major release.
    @property
    def has_automatic_renewal(self):
        warnings.warn(
            "has_automatic_renewal is deprecated. Use renewal_triggered_by instead.",
            DeprecationWarning,
        )
        return self.renewal_triggered_by != self.RENEWAL_TRIGGERED_BY.USER

    # TODO: has_automatic_renewal deprecated. Remove in the next major release.
    @has_automatic_renewal.setter
    def has_automatic_renewal(self, value):
        warnings.warn(
            "has_automatic_renewal is deprecated. Use renewal_triggered_by instead.",
            DeprecationWarning,
        )
        self.renewal_triggered_by = (
            self.RENEWAL_TRIGGERED_BY.TASK if value else self.RENEWAL_TRIGGERED_BY.USER
        )

    # TODO: has_automatic_renewal deprecated. Remove in the next major release.
    @has_automatic_renewal.deleter
    def has_automatic_renewal(self):
        warnings.warn(
            "has_automatic_renewal is deprecated. Use renewal_triggered_by instead.",
            DeprecationWarning,
        )
        del self.renewal_triggered_by

    def create_renew_order(self):
        """
        Create order for plan renewal
        """
        userplan = self.user_plan
        # Recalculated before the first save: the proforma is created on insert.
        order = AbstractOrder.get_concrete_model()(
            user=userplan.user,
            plan=userplan.plan,
            pricing=userplan.recurring.pricing,
            amount=userplan.recurring.amount,
            tax=userplan.recurring.tax,  # Fallback value in case of VIES fault
            currency=userplan.recurring.currency,
        )
        order.recalculate(
            userplan.recurring.amount, userplan.user.billinginfo, use_default=False
        )
        order.save()

        # Save new value of tax
        userplan.recurring.tax = order.tax
        userplan.recurring.save()
        return order

    def set_all_fields_default(self):
        """
        Set all fields to default values
        """
        self.token = None
        self.payment_provider = None
        self.pricing = None
        self.amount = None
        self.tax = None
        self.currency = None
        self.renewal_triggered_by = self.RENEWAL_TRIGGERED_BY.USER
        self.token_verified = False
        self.card_expire_year = None
        self.card_expire_month = None
        self.card_masked_number = None


class AbstractPricing(BaseMixin, models.Model):
    """
    Type of plan period that could be purchased (e.g. 10 days, month, year, etc)
    """

    name = models.CharField(_("name"), max_length=100)
    period = models.PositiveIntegerField(
        _("period"), default=30, null=True, blank=True, db_index=True
    )
    url = models.URLField(
        max_length=200,
        blank=True,
        help_text=_(
            "Optional link to page with more information (for clickable pricing table headers)"
        ),
    )

    class Meta:
        abstract = True
        ordering = ("period",)
        verbose_name = _("Pricing")
        verbose_name_plural = _("Pricings")

    def __str__(self):
        return "%s (%d " % (self.name, self.period) + "%s)" % _("days")


class AbstractQuota(BaseMixin, OrderedModel):
    """
    Single countable or boolean property of system (limitation).
    """

    codename = models.CharField(
        _("codename"), max_length=50, unique=True, db_index=True
    )
    name = models.CharField(_("name"), max_length=100)
    unit = models.CharField(_("unit"), max_length=100, blank=True)
    description = models.TextField(_("description"), blank=True)
    is_boolean = models.BooleanField(_("is boolean"), default=False)
    url = models.CharField(
        max_length=200,
        blank=True,
        help_text=_(
            "Optional link to page with more information (for clickable pricing table headers)"
        ),
    )

    class Meta:
        abstract = True
        ordering = ("order",)
        verbose_name = _("Quota")
        verbose_name_plural = _("Quotas")

    def __str__(self):
        return "%s" % (self.codename,)


class PlanPricingManager(models.Manager):
    def get_queryset(self):
        return (
            super(PlanPricingManager, self)
            .get_queryset()
            .select_related("plan", "pricing")
        )


class AbstractPlanPricing(BaseMixin, models.Model):
    plan = models.ForeignKey("Plan", on_delete=models.CASCADE)
    pricing = models.ForeignKey("Pricing", on_delete=models.CASCADE)
    price = models.DecimalField(max_digits=7, decimal_places=2, db_index=True)
    order = models.IntegerField(default=0, null=False, blank=False)
    has_automatic_renewal = models.BooleanField(
        _("has automatic renewal"),
        help_text=_("Use automatic renewal if possible?"),
        default=False,
    )
    visible = models.BooleanField(
        _("is visible by default"),
        help_text=_("Is visible in current offer"),
        default=True,
    )

    objects = PlanPricingManager()

    class Meta:
        abstract = True
        ordering = (
            "order",
            "pricing__period",
        )
        verbose_name = _("Plan pricing")
        verbose_name_plural = _("Plans pricings")

    def __str__(self):
        return f"{self.plan.name} {self.pricing} {'recurring' if self.has_automatic_renewal else ''}"


class PlanQuotaManager(models.Manager):
    def get_queryset(self):
        return (
            super(PlanQuotaManager, self).get_queryset().select_related("plan", "quota")
        )


class AbstractPlanQuota(BaseMixin, models.Model):
    plan = models.ForeignKey("Plan", on_delete=models.CASCADE)
    quota = models.ForeignKey("Quota", on_delete=models.CASCADE)
    value = models.BigIntegerField(default=1, null=True, blank=True)

    objects = PlanQuotaManager()

    class Meta:
        abstract = True
        verbose_name = _("Plan quota")
        verbose_name_plural = _("Plans quotas")


class AbstractOrder(BaseMixin, models.Model):
    """
    Order in this app supports only one item per order. This item is defined by
    plan and pricing attributes. If both are defined the order represents buying
    an account extension.

    If only plan is provided (with pricing set to None) this means that user purchased
    a plan upgrade.
    """

    STATUS = Enumeration(
        [
            (1, "NEW", pgettext_lazy("Order status", "new")),
            (2, "COMPLETED", pgettext_lazy("Order status", "completed")),
            (3, "NOT_VALID", pgettext_lazy("Order status", "not valid")),
            (4, "CANCELED", pgettext_lazy("Order status", "canceled")),
            (5, "RETURNED", pgettext_lazy("Order status", "returned")),
        ]
    )

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name=_("user"), on_delete=models.CASCADE
    )
    flat_name = models.CharField(max_length=200, blank=True, null=True)
    plan = models.ForeignKey(
        "Plan",
        verbose_name=_("plan"),
        related_name="plan_order",
        on_delete=models.CASCADE,
    )
    pricing = models.ForeignKey(
        "Pricing",
        blank=True,
        null=True,
        verbose_name=_("pricing"),
        on_delete=models.CASCADE,
    )  # if pricing is None the order is upgrade plan, not buy new pricing
    completed = models.DateTimeField(
        _("completed"), null=True, blank=True, db_index=True
    )
    plan_extended_from = models.DateField(
        _("plan extended from"),
        help_text=_("The plan was extended from this date"),
        null=True,
        blank=True,
    )
    plan_extended_until = models.DateField(
        _("plan extended until"),
        help_text=("The plan was extended until this date"),
        null=True,
        blank=True,
    )
    # Snapshot of UserPlan state captured by ``complete_order`` *before*
    # ``UserPlan.extend_account`` runs. ``return_order`` uses it to reverse
    # the exact same number of days that were added, which is the only way
    # to undo extensions that started from an expired (or ``None``) state:
    # in those cases ``extend_account`` advances ``expire`` to
    # ``localdate() + pricing.period`` rather than
    # ``previous_expire + pricing.period`` -> a naive
    # ``expire -= pricing.period`` rewind would land *later* than where the
    # plan was before the order, leaving stale paid-plan time the user no
    # longer owns. ``userplan_plan_before`` similarly lets ``return_order``
    # restore the plan itself when an order is fully unwound (free -> paid
    # -> refund), so a refunded first purchase doesn't strand the user on a
    # paid plan with ``expire=None``. All three fields are nullable: legacy
    # orders completed before these snapshots existed don't have them, and
    # ``return_order`` keeps the old subtract-period / keep-plan fallback for
    # them.
    userplan_expire_before = models.DateField(
        _("user plan expire before"),
        help_text=_(
            "Snapshot of ``UserPlan.expire`` taken before this order extended "
            "the user's plan. Used to restore expire on refund."
        ),
        null=True,
        blank=True,
    )
    userplan_active_before = models.BooleanField(
        _("user plan active before"),
        help_text=_(
            "Snapshot of ``UserPlan.active`` taken before this order extended "
            "the user's plan. Doubles as the marker that a snapshot was taken: "
            "it's None for legacy orders completed before the snapshot fields "
            "existed and either True or False for new orders."
        ),
        null=True,
        blank=True,
    )
    userplan_plan_before = models.ForeignKey(
        "Plan",
        verbose_name=_("user plan plan before"),
        related_name="+",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        help_text=_(
            "Snapshot of ``UserPlan.plan`` taken before this order extended "
            "the user's plan. Used to restore the plan on refund when the "
            "order is fully unwound: without it, refunding a first purchase "
            "(free -> paid) would leave the user on the paid plan with "
            "expire=None. None for legacy orders predating this field."
        ),
    )
    amount = models.DecimalField(
        _("amount"), max_digits=7, decimal_places=2, db_index=True
    )
    tax = models.DecimalField(
        _("tax"), max_digits=4, decimal_places=2, db_index=True, null=True, blank=True
    )  # Tax=None is when tax is not applicable
    gross_amount = models.DecimalField(
        _("gross amount"),
        max_digits=7,
        decimal_places=2,
        null=True,
        blank=True,
        help_text=_(
            "Tax-inclusive total of the order, for orders priced tax-inclusive "
            "(e.g. a fixed amount charged by the payment provider). When set, "
            "it is the order total and the tax amount is the difference "
            "between it and the net amount; the net amount is then expected "
            "to be derived from it with net_from_gross(). Leave empty to "
            "compute the total from the net amount and the tax rate."
        ),
    )
    currency = models.CharField(_("currency"), max_length=3, default="EUR")
    status = models.IntegerField(_("status"), choices=STATUS, default=STATUS.NEW)

    def __str__(self):
        return _("Order #%(id)d") % {"id": self.id}

    @staticmethod
    def net_from_gross(gross_amount, tax):
        """Net amount for a tax-inclusive total: gross minus the tax computed
        from the gross with the coefficient ``tax / (100 + tax)``.

        Rounding the product of a net cent value and a rate leaves gaps: at
        21 % only 100 of every 121 gross cent values are reachable, so a
        fixed tax-inclusive price cannot in general be represented by a net
        amount and a rate. Splitting the gross with the coefficient method
        (permitted by EU VAT rules next to the net-based one) always yields
        net + tax == gross on the cent grid. The tax amount is rounded half
        up.

        ``tax=None`` (tax not applicable) and ``tax=0`` return the gross
        unchanged.
        """
        gross_amount = Decimal(gross_amount)
        if tax is None:
            return gross_amount
        tax = Decimal(tax)
        tax_amount = (gross_amount * tax / (100 + tax)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        return gross_amount - tax_amount

    def clean(self):
        super().clean()
        self.validate_gross_amount()

    def validate_gross_amount(self):
        """Reject a ``gross_amount`` that is not the tax-inclusive form of
        ``amount`` and ``tax``.

        The gross may differ from ``amount * (1 + tax / 100)`` only by the
        rounding of the tax amount, i.e. by less than one cent. A larger
        difference means the two fields describe different prices, and an
        invoice made from the order would not add up.
        """
        if self.gross_amount is None:
            return
        if self.amount is None:
            raise ValidationError(
                {"gross_amount": _("Gross amount requires a net amount.")}
            )
        tax = Decimal(0) if self.tax is None else Decimal(self.tax)
        computed_total = Decimal(self.amount) * (100 + tax) / 100
        if abs(Decimal(self.gross_amount) - computed_total) >= Decimal("0.01"):
            raise ValidationError(
                {
                    "gross_amount": _(
                        "Gross amount %(gross)s is not the tax-inclusive form of "
                        "net amount %(net)s at %(tax)s %% tax (expected about "
                        "%(expected)s)."
                    )
                    % {
                        "gross": self.gross_amount,
                        "net": self.amount,
                        "tax": tax,
                        "expected": computed_total.quantize(Decimal("0.01")),
                    }
                }
            )

    def save(self, *args, **kwargs):
        self.validate_gross_amount()
        super().save(*args, **kwargs)

    @property
    def name(self):
        """
        Support for two kind of Order names:
        * (preferred) dynamically generated from Plan and Pricing (if flatname is not provided) (translatable)
        * (legacy) just return flat name, which is any text (not translatable)

        Flat names are only introduced for legacy system support, when you need to migrate old orders into
        django-plans and you cannot match Plan&Pricings convention.
        """
        if self.flat_name:
            return self.flat_name
        else:
            return "%s %s %s " % (
                _("Plan"),
                self.plan.name,
                "(upgrade)" if self.pricing is None else "- %s" % self.pricing,
            )

    def is_ready_for_payment(self):
        return self.status == self.STATUS.NEW and (now() - self.created).days < getattr(
            settings, "PLANS_ORDER_EXPIRATION", 14
        )

    def get_plan_extended_from(self):
        if self.completed is not None:
            return self.plan_extended_from
        if not self.extends_account():
            return None
        return self.user.userplan.get_plan_extended_from(self.plan)

    def get_plan_extended_until(self):
        if self.completed is not None:
            return self.plan_extended_until
        if not self.extends_account():
            return None
        return self.user.userplan.get_plan_extended_until(self.plan, self.pricing)

    @transaction.atomic()
    def complete_order(self):
        # Lock the order to ensure only one completed order is processed at a time
        self._lock_and_refresh(self.COMPLETION_FIELDS)

        if self.completed is None:
            if self.extends_account():
                status = self._extend_user_account()
            else:
                self._clear_user_account_extension()
                status = True
            self.completed = now()
            if status:
                self.status = self.STATUS.COMPLETED
            else:
                self.status = self.STATUS.NOT_VALID
            self.save()
            order_completed.send(self)
            return True
        else:
            self._check_owner_unchanged()
            self._lock_and_refresh(self.REFUND_FIELDS)
            return False

    def extends_account(self):
        """Whether completing this order extends its user's plan.

        ``PLANS_ORDER_EXTENDS_ACCOUNT`` names a callable ``(order) -> bool``
        for orders the buyer pays for but does not use (e.g. gift codes);
        such an order completes and returns without touching the UserPlan.
        """
        extends_account = getattr(settings, "PLANS_ORDER_EXTENDS_ACCOUNT", None)
        return extends_account is None or import_name(extends_account)(self)

    def _clear_user_account_extension(self):
        # return_order reads these to decide what to take back.
        self.plan_extended_from = self.plan_extended_until = None
        self.userplan_expire_before = self.userplan_active_before = None
        self.userplan_plan_before = None

    def _extend_user_account(self):
        # Lock the UserPlan row to serialize concurrent modifications
        # (e.g. multiple payments for the same user processed simultaneously).
        # Without this, concurrent transactions read stale expire/plan values,
        # causing extensions not to stack and refunds to over-subtract.
        # Uses filter().first() instead of get() to avoid DoesNotExist when
        # the user has no UserPlan row (e.g. in test setups with baker).
        locked = (
            AbstractUserPlan.get_concrete_model()
            .objects.select_for_update()
            .filter(user=self.user)
            .first()
        )
        if locked is not None:
            self.user.userplan.refresh_from_db()
        # Snapshot the UserPlan state *before* extend_account runs so
        # return_order can rewind by the exact number of days the
        # extension added. extend_account/reduce_account are otherwise
        # asymmetric for plans that were expired (or had expire=None) at
        # completion time: extend_account jumps expire forward to
        # ``localdate() + pricing.period`` instead of
        # ``previous_expire + pricing.period``, while reduce_account
        # always rewinds by exactly ``pricing.period`` days.
        self.userplan_expire_before = self.user.userplan.expire
        self.userplan_active_before = self.user.userplan.active
        self.userplan_plan_before = self.user.userplan.plan
        self.plan_extended_from = self.user.userplan.get_plan_extended_from(self.plan)
        status = self.user.userplan.extend_account(self.plan, self.pricing)
        self.plan_extended_until = self.user.userplan.expire
        return status

    EXTENSION_FIELDS = [
        "plan_extended_from",
        "plan_extended_until",
        "userplan_expire_before",
        "userplan_active_before",
        "userplan_plan_before",
    ]
    COMPLETION_FIELDS = ["status", "completed"]
    REFUND_FIELDS = [*COMPLETION_FIELDS, "user", "plan", "pricing", *EXTENSION_FIELDS]

    def _lock_and_refresh(self, fields):
        """Lock the order row and re-read the fields completion or return decide on.

        A stale instance then neither completes nor returns the order twice,
        and the caller's unsaved changes to other fields survive. A refund
        takes back the persisted plan and pricing; completion extends by
        the caller's.
        """
        user_field = self._meta.get_field("user")
        user = self.user if user_field.is_cached(self) else None
        self.refresh_from_db(
            fields=list(fields),
            from_queryset=AbstractOrder.get_concrete_model()._base_manager.select_for_update(),
        )
        # refresh_from_db drops cached relations; keep the caller's user, whose
        # userplan the refund updates, unless the order now belongs to another.
        if user is not None and user.pk == self.user_id:
            user_field.set_cached_value(self, user)

    @transaction.atomic()
    def return_order(self):
        if self.status == self.STATUS.RETURNED:
            return
        # Before any lock: complete_order locks the order, then the UserPlan.
        self._check_returnable()
        # UserPlan first, then the order: refunds of stacked orders write
        # each other's rows under the UserPlan lock. The order lock also
        # serializes refunds of a non-extending order, which reduces no
        # UserPlan, since cancel_invoice's check alone is racy.
        locked_user_id = self._meta.get_field("user").to_python(self.user_id)
        AbstractUserPlan.get_concrete_model().objects.select_for_update().filter(
            user_id=locked_user_id
        ).first()
        self._lock_and_refresh(self.REFUND_FIELDS)
        if self.status == self.STATUS.RETURNED:
            return
        self._check_returnable()
        if self.user_id != locked_user_id:
            raise ValueError(
                f"Order {self.pk} was reassigned to user {self.user_id} meanwhile; reload it before returning"
            )
        if self.status == self.STATUS.COMPLETED and self._extended_user_account():
            self._reduce_user_account()
        self.status = self.STATUS.RETURNED
        for invoice in self.get_invoices():
            invoice.cancel_invoice()
        # Saving every field would write a stale copy's amount, tax or
        # flat_name over the persisted ones.
        self.save(update_fields=["status", "updated_at"])

    def _check_owner_unchanged(self):
        """Refuse a copy of an order reassigned to another user meanwhile.

        Called under the order lock, before ``_lock_and_refresh`` replaces
        the copy's owner: a duplicate completion would otherwise hand the
        copy the new owner, and its refund would then pass the reassignment
        check in ``return_order``.
        """
        persisted_user_id = (
            type(self)
            ._base_manager.filter(pk=self.pk)
            .values_list("user_id", flat=True)
            .get()
        )
        if self._meta.get_field("user").to_python(self.user_id) != persisted_user_id:
            raise ValueError(
                f"Order {self.pk} was reassigned to user {persisted_user_id} meanwhile; reload it"
            )

    def _check_returnable(self):
        if self.status not in (self.STATUS.COMPLETED, self.STATUS.NOT_VALID):
            raise ValueError(
                f"Cannot return order with status other than COMPLETED and NOT_VALID: {self.status}"
            )

    def _extended_user_account(self):
        """Whether completing this order extended its user's plan.

        Read from what ``_extend_user_account`` stored, so a refund takes
        back what the completion added even if ``extends_account()`` now
        answers differently; a partly stored extension goes to the window
        check. Only a priced order with nothing stored (one that did not
        extend, or a legacy one) falls back to asking it; an unpriced one
        has nothing to take back.
        """
        if any(
            self.serializable_value(field) is not None
            for field in self.EXTENSION_FIELDS
        ):
            return True
        if self.pricing is None:
            return False
        # Classify by the persisted order, not the caller's stale copy.
        return type(self)._base_manager.get(pk=self.pk).extends_account()

    def _reduce_user_account(self):
        if self.pricing is not None:
            extended_from = self.plan_extended_from
            if extended_from is None and self.completed is not None:
                extended_from = localdate(self.completed)
            # Should never happen, but make sure we reduce for the same number of days as we extended.
            if (
                self.plan_extended_until is None
                or extended_from is None
                or self.plan_extended_until - extended_from
                != timedelta(days=self.pricing.period)
            ):
                raise ValueError(
                    f"Invalid order state: completed={self.completed}, "
                    f"plan_extended_from={self.plan_extended_from}, "
                    f"plan_extended_until={self.plan_extended_until}, "
                    f"pricing.period={self.pricing.period}"
                )
        locked = (
            AbstractUserPlan.get_concrete_model()
            .objects.select_for_update()
            .filter(user=self.user)
            .first()
        )
        if locked is not None:
            self.user.userplan.refresh_from_db()
        self.user.userplan.reduce_account(self.pricing, order=self)

    def get_invoices_proforma(self):
        return AbstractInvoice.get_concrete_model().proforma.filter(order=self)

    def get_invoices(self):
        return AbstractInvoice.get_concrete_model().invoices.filter(order=self)

    def get_credit_notes(self):
        return AbstractInvoice.get_concrete_model().credit_notes.filter(order=self)

    def get_all_invoices(self):
        return self.invoice_set.order_by("issued", "issued_duplicate", "pk")

    def get_plan_pricing(self):
        return AbstractPlanPricing.get_concrete_model().objects.get(
            plan=self.plan, pricing=self.pricing
        )

    def tax_total(self):
        """Tax amount of the order: ``total() - amount``, zero when tax is
        not applicable."""
        if self.tax is None:
            return Decimal("0.00")
        else:
            return self.total() - self.amount

    def total(self):
        """Tax-inclusive total of the order.

        ``gross_amount`` when the order is priced tax-inclusive, otherwise
        the net ``amount`` with the ``tax`` rate applied, rounded to cents.
        """
        if self.gross_amount is not None:
            return Decimal(self.gross_amount).quantize(Decimal("1.00"))
        if self.tax is not None:
            return (Decimal(self.amount) * (Decimal(self.tax) + 100) / 100).quantize(
                Decimal("1.00")
            )
        else:
            return self.amount

    def get_absolute_url(self):
        return reverse("order", kwargs={"pk": self.pk})

    def recalculate(self, amount, billing_info, request=None, use_default=True):
        """
        Calculates and return pre-filled Order
        """
        self.amount = amount
        self.currency = get_currency()

        country = getattr(billing_info, "country", None)
        if country is None:
            country = get_country_code(request)
        else:
            country = country.code

        if hasattr(billing_info, "tax_number") and billing_info.tax_number:
            from plans.base.models import AbstractBillingInfo

            tax_number = AbstractBillingInfo.get_full_tax_number(
                billing_info.tax_number, country
            )
        else:
            tax_number = None

        tax_rate, request_successful = utils.get_tax_rate(country, tax_number, request)
        if (
            use_default or request_successful
        ):  # Don't change the tax, if the request was not successful
            self.tax = tax_rate

    class Meta:
        ordering = ("-created",)
        abstract = True
        verbose_name = _("Order")
        verbose_name_plural = _("Orders")


class InvoiceManager(models.Manager):
    def get_queryset(self):
        return (
            super(InvoiceManager, self)
            .get_queryset()
            .filter(type=AbstractInvoice.INVOICE_TYPES["INVOICE"])
        )


class InvoiceProformaManager(models.Manager):
    def get_queryset(self):
        return (
            super(InvoiceProformaManager, self)
            .get_queryset()
            .filter(type=AbstractInvoice.INVOICE_TYPES["PROFORMA"])
        )


class InvoiceDuplicateManager(models.Manager):
    def get_queryset(self):
        return (
            super(InvoiceDuplicateManager, self)
            .get_queryset()
            .filter(type=AbstractInvoice.INVOICE_TYPES["DUPLICATE"])
        )


class CreditNoteManager(models.Manager):
    def get_queryset(self):
        return (
            super(CreditNoteManager, self)
            .get_queryset()
            .filter(type=AbstractInvoice.INVOICE_TYPES["CREDIT_NOTE"])
        )


def get_initial_number(older_invoices):
    return (
        older_invoices.order_by("number").values_list("number", flat=True).last() or 0
    ) + 1


class AbstractInvoice(BaseMixin, models.Model):
    """
    Single invoice document.
    """

    INVOICE_TYPES = Enumeration(
        [
            (1, "INVOICE", _("Invoice")),
            (2, "DUPLICATE", _("Invoice Duplicate")),
            (3, "PROFORMA", pgettext_lazy("proforma", "Order confirmation")),
            (4, "CREDIT_NOTE", _("Credit note")),
        ]
    )

    objects = models.Manager()
    invoices = InvoiceManager()
    proforma = InvoiceProformaManager()
    duplicates = InvoiceDuplicateManager()
    credit_notes = CreditNoteManager()

    class NUMBERING:
        """Used as a choices for settings.PLANS_INVOICE_COUNTER_RESET"""

        DAILY = 1
        MONTHLY = 2
        ANNUALLY = 3

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name=_("user"), on_delete=models.CASCADE
    )
    order = models.ForeignKey(
        "Order", verbose_name=_("order"), on_delete=models.CASCADE
    )
    credit_note_for = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="issued_credit_notes",
        verbose_name=_("Credit note for"),
    )
    number = models.IntegerField(db_index=True)
    full_number = models.CharField(max_length=200)
    type = models.IntegerField(
        choices=INVOICE_TYPES, default=INVOICE_TYPES.INVOICE, db_index=True
    )
    issued = models.DateField(db_index=True)
    issued_duplicate = models.DateField(db_index=True, null=True, blank=True)
    selling_date = models.DateField(db_index=True, null=True, blank=True)
    payment_date = models.DateField(db_index=True)
    unit_price_net = models.DecimalField(max_digits=7, decimal_places=2)
    quantity = models.IntegerField(default=1)
    total_net = models.DecimalField(max_digits=7, decimal_places=2)
    total = models.DecimalField(max_digits=7, decimal_places=2)
    tax_total = models.DecimalField(max_digits=7, decimal_places=2)
    tax = models.DecimalField(
        max_digits=4, decimal_places=2, db_index=True, null=True, blank=True
    )  # Tax=None is whet tax is not applicable
    rebate = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal(0))
    currency = models.CharField(max_length=3, default="EUR")
    item_description = models.CharField(max_length=200)
    buyer_name = models.CharField(max_length=200, verbose_name=_("Name"), blank=True)
    buyer_street = models.CharField(
        max_length=200, verbose_name=_("Street"), blank=True
    )
    buyer_zipcode = models.CharField(
        max_length=200, verbose_name=_("Zip code"), blank=True
    )
    buyer_city = models.CharField(max_length=200, verbose_name=_("City"), blank=True)
    buyer_country = CountryField(verbose_name=_("Country"), default="PL", blank=True)
    buyer_tax_number = models.CharField(
        max_length=200, blank=True, verbose_name=_("TAX/VAT number")
    )
    shipping_name = models.CharField(max_length=200, verbose_name=_("Name"), blank=True)
    shipping_street = models.CharField(
        max_length=200, verbose_name=_("Street"), blank=True
    )
    shipping_zipcode = models.CharField(
        max_length=200, verbose_name=_("Zip code"), blank=True
    )
    shipping_city = models.CharField(max_length=200, verbose_name=_("City"), blank=True)
    shipping_country = CountryField(verbose_name=_("Country"), default="PL", blank=True)
    require_shipment = models.BooleanField(default=False, db_index=True)
    issuer_name = models.CharField(max_length=200, verbose_name=_("Name"))
    issuer_street = models.CharField(max_length=200, verbose_name=_("Street"))
    issuer_zipcode = models.CharField(max_length=200, verbose_name=_("Zip code"))
    issuer_city = models.CharField(max_length=200, verbose_name=_("City"))
    issuer_country = CountryField(verbose_name=_("Country"), default="PL")
    issuer_tax_number = models.CharField(
        max_length=200, blank=True, verbose_name=_("TAX/VAT number")
    )
    cancellation_reason = models.TextField(_("Cancellation reason"), blank=True)

    class Meta:
        abstract = True
        verbose_name = _("Invoice")
        verbose_name_plural = _("Invoices")

    def __str__(self):
        return self.full_number

    def get_absolute_url(self):
        return reverse("invoice_preview_html", kwargs={"pk": self.pk})

    def clean(self):
        if self.number is None:
            Invoice = self.get_concrete_model()
            invoice_counter_reset = getattr(
                settings, "PLANS_INVOICE_COUNTER_RESET", Invoice.NUMBERING.MONTHLY
            )
            invoice_counter_reset_name = invoice_counter_reset

            # To avoid duplicates as well as gaps in the sequence, we are using django-sequences
            # to generate sequence number for each invoice
            # We keep the old sequence generating mechanism to get lower initial value,
            # so that the sequence will continue backward compatibly
            older_invoices = Invoice.objects.filter(type=self.type)
            initial_number = None
            if invoice_counter_reset == Invoice.NUMBERING.DAILY:
                invoice_counter_value = (
                    f"{self.issued.year}_{self.issued.month}_{self.issued.day}"
                )
                older_invoices = older_invoices.filter(issued=self.issued)
            elif invoice_counter_reset == Invoice.NUMBERING.MONTHLY:
                invoice_counter_value = f"{self.issued.year}_{self.issued.month}"
                # Range predicates instead of __year/__month: the extraction
                # lookups are not sargable, so on a large invoice table the
                # planner walked the `number` index backwards (get_initial_number
                # orders by number) reading the whole table instead of using
                # the index on `issued`.
                month_start = self.issued.replace(day=1)
                next_month_start = (month_start + timedelta(days=31)).replace(day=1)
                older_invoices = older_invoices.filter(
                    issued__gte=month_start,
                    issued__lt=next_month_start,
                )
            elif invoice_counter_reset == Invoice.NUMBERING.ANNUALLY:
                invoice_counter_value = f"{self.issued.year}"
                year_start = self.issued.replace(month=1, day=1)
                older_invoices = older_invoices.filter(
                    issued__gte=year_start,
                    issued__lt=year_start.replace(year=year_start.year + 1),
                )
            elif callable(invoice_counter_reset):
                invoice_counter_value, initial_number = invoice_counter_reset(self)
                invoice_counter_reset_name = "call"
            else:
                raise ImproperlyConfigured(
                    "PLANS_INVOICE_COUNTER_RESET can be set only to these values: daily, monthly, yearly."
                )

            # get initial value for backward compatibility
            if initial_number:
                self.initial_number = initial_number
            else:
                self.initial_number = get_initial_number(older_invoices)
            self.sequence_name = f"invoice_numbers_{self.type}_{invoice_counter_reset_name}_{invoice_counter_value}"

    def save(self, *args, **kwargs):
        with transaction.atomic():
            if self.number is None:
                self.number = get_next_value(
                    self.sequence_name, initial_value=self.initial_number
                )
            super(AbstractInvoice, self).save(*args, **kwargs)

        # We need to generate full number based on what invoice sequence number actually ended up in DB
        self.refresh_from_db()
        if self.full_number == "":
            self.full_number = self.get_full_number()
        super(AbstractInvoice, self).save(update_fields=["full_number"])

    #    def validate_unique(self, exclude=None):
    #        super(Invoice, self).validate_unique(exclude)
    #        if self.type == Invoice.INVOICE_TYPES.INVOICE:
    #            if Invoice.objects.filter(order=self.order).count():
    #                raise ValidationError("Duplicate invoice for order")
    #        if self.type in (Invoice.INVOICE_TYPES.INVOICE, Invoice.INVOICE_TYPES.PROFORMA):
    #            pass

    def get_full_number(self):
        """
        Generates on the fly invoice full number from template provided by ``settings.PLANS_INVOICE_NUMBER_FORMAT``.
        ``Invoice`` object is provided as ``invoice`` variable to the template, therefore all object fields
        can be used to generate full number format.

        .. warning::

            This is only used to prepopulate ``full_number`` field on saving new invoice.
            To get invoice full number always use ``full_number`` field.

        :return: string (generated full number)
        """
        format = getattr(
            settings,
            "PLANS_INVOICE_NUMBER_FORMAT",
            "{{ invoice.number }}/"
            "{% if invoice.type == invoice.INVOICE_TYPES.PROFORMA %}PF{% else %}FV{% endif %}"
            "/{{ invoice.issued|date:'m/Y' }}",
        )
        return Template(format).render(Context({"invoice": self}))

    def set_issuer_invoice_data(self):
        """
        Fills models object with issuer data copied from ``settings.PLANS_INVOICE_ISSUER``

        :raise: ImproperlyConfigured
        """
        try:
            issuer = getattr(settings, "PLANS_INVOICE_ISSUER")
        except Exception:
            raise ImproperlyConfigured(
                "Please set PLANS_INVOICE_ISSUER in order to make an invoice."
            )
        self.issuer_name = issuer["issuer_name"]
        self.issuer_street = issuer["issuer_street"]
        self.issuer_zipcode = issuer["issuer_zipcode"]
        self.issuer_city = issuer["issuer_city"]
        self.issuer_country = issuer["issuer_country"]
        self.issuer_tax_number = issuer["issuer_tax_number"]

    def set_buyer_invoice_data(self, billing_info):
        """
        Fill buyer invoice billing and shipping data by copy them from provided user's ``BillingInfo`` object.

        :param billing_info: BillingInfo object
        :type billing_info: BillingInfo
        """
        self.buyer_name = billing_info.name
        self.buyer_street = billing_info.street
        self.buyer_zipcode = billing_info.zipcode
        self.buyer_city = billing_info.city
        self.buyer_country = billing_info.country
        self.buyer_tax_number = billing_info.tax_number

        self.shipping_name = billing_info.shipping_name or billing_info.name
        self.shipping_street = billing_info.shipping_street or billing_info.street
        self.shipping_zipcode = billing_info.shipping_zipcode or billing_info.zipcode
        self.shipping_city = billing_info.shipping_city or billing_info.city
        # TODO: Should allow shipping to other country? Not think so
        self.shipping_country = billing_info.country

    def copy_from_order(self, order):
        """
        Filling orders details likes totals, taxes, etc and linking provided ``Order`` object with an invoice

        :param order: Order object
        :type order: Order
        """
        self.order = order
        self.user = order.user
        self.unit_price_net = order.amount
        self.total_net = order.amount
        self.total = order.total()
        self.tax_total = order.total() - order.amount
        self.tax = order.tax
        self.currency = order.currency
        if Site is not None:
            self.item_description = "%s - %s" % (
                Site.objects.get_current().name,
                order.name,
            )
        else:
            self.item_description = order.name

    @classmethod
    def create(cls, order, invoice_type):
        BillingInfo = AbstractBillingInfo.get_concrete_model()
        try:
            billing_info = BillingInfo.objects.get(user=order.user)
        except BillingInfo.DoesNotExist:
            return

        language_code = get_user_language(order.user)

        if language_code is not None:
            translation.activate(language_code)

        day = localdate()
        pday = order.completed
        if invoice_type == cls.INVOICE_TYPES["PROFORMA"]:
            pday = day + timedelta(days=14)

        invoice = cls(
            issued=day, selling_date=order.completed, payment_date=pday
        )  # FIXME: 14 - this should set accordingly to ORDER_TIMEOUT in days
        invoice.type = invoice_type
        invoice.copy_from_order(order)
        invoice.set_issuer_invoice_data()
        invoice.set_buyer_invoice_data(billing_info)
        invoice.clean()
        invoice.save()
        if language_code is not None:
            translation.deactivate()

        return invoice

    def send_invoice_by_email(self):
        if self.type in getattr(
            settings, "PLANS_SEND_EMAILS_DISABLED_INVOICE_TYPES", []
        ):
            return

        language_code = get_user_language(self.user)

        if language_code is not None:
            translation.activate(language_code)
        mail_context = {
            "user": self.user,
            "invoice_type": self.get_type_display(),
            "invoice_number": self.get_full_number(),
            "order": self.order.id,
            "order_object": self.order,
            "url": self.get_absolute_url(),
        }
        if language_code is not None:
            translation.deactivate()
        send_template_email(
            [self.user.email],
            "mail/invoice_created_title.txt",
            "mail/invoice_created_body.txt",
            mail_context,
            language_code,
        )

    def is_UE_customer(self):
        return EUTaxationPolicy.is_in_EU(self.buyer_country.code)

    def cancel_invoice(self, reason=""):
        """
        Cancels the invoice by creating a credit note.
        It also returns the associated order.
        """
        Invoice = self.get_concrete_model()
        if self.type != Invoice.INVOICE_TYPES.INVOICE:
            raise ValidationError(_("Only invoices can be cancelled."))

        if self.issued_credit_notes.exists():
            raise ValidationError(
                _("This invoice has already been cancelled by a credit note.")
            )

        # Create the credit note
        credit_note = Invoice()
        credit_note.type = Invoice.INVOICE_TYPES.CREDIT_NOTE
        credit_note.credit_note_for = self
        credit_note.cancellation_reason = reason

        # Copy data from original invoice
        credit_note.user = self.user
        credit_note.order = self.order
        credit_note.issued = localdate()
        credit_note.payment_date = (
            self.payment_date
        )  # Use original invoice's payment_date
        credit_note.selling_date = self.selling_date

        # Negate values
        # Guard optional fields: subclasses may set unit_price_net, rebate,
        # or item_description to None to indicate they don't use them.
        if self.unit_price_net is not None:
            credit_note.unit_price_net = -self.unit_price_net
        credit_note.quantity = self.quantity
        credit_note.total_net = -self.total_net
        credit_note.total = -self.total
        credit_note.tax_total = -self.tax_total
        credit_note.tax = self.tax  # Tax rate stays the same
        if self.rebate is not None:
            credit_note.rebate = self.rebate
        credit_note.currency = self.currency

        if self.item_description is not None:
            credit_note.item_description = (
                _("Credit note for invoice %s") % self.full_number
            )
        self._copy_addresses_to_credit_note(credit_note)

        # Clean and save
        credit_note.clean()  # This sets up numbering
        credit_note.save()

        return credit_note

    def create_partial_credit_note(self, net_amount, tax_amount, reason=""):
        """
        Creates a partial credit note with custom amounts.
        User input: positive = refund to customer, negative = additional charge.
        """
        Invoice = self.get_concrete_model()
        if self.type != Invoice.INVOICE_TYPES.INVOICE:
            raise ValidationError(_("Only invoices can have partial credit notes."))

        # Build kwargs, skipping fields that subclasses may have set to None
        kwargs = dict(
            type=Invoice.INVOICE_TYPES.CREDIT_NOTE,
            credit_note_for=self,
            user=self.user,
            order=self.order,
            issued=localdate(),
            payment_date=self.payment_date,  # Use original invoice's payment_date
            selling_date=self.selling_date,
            quantity=1,
            total_net=-net_amount,
            tax_total=-tax_amount,
            total=-(net_amount + tax_amount),
            tax=self.tax,
            currency=self.currency,
        )
        if self.unit_price_net is not None:
            kwargs["unit_price_net"] = -net_amount
        if self.rebate is not None:
            kwargs["rebate"] = self.rebate
        credit_note = Invoice(**kwargs)

        total_user_input = net_amount + tax_amount
        action = (
            "Refund"
            if total_user_input > 0
            else "Additional charge" if total_user_input < 0 else "Adjustment"
        )
        if self.item_description is not None:
            credit_note.item_description = _("%s for invoice %s: %s") % (
                action,
                self.full_number,
                reason,
            )
        credit_note.cancellation_reason = "%s: %s" % (action, reason)

        self._copy_addresses_to_credit_note(credit_note)
        credit_note.clean()
        credit_note.save()
        return credit_note

    def _copy_addresses_to_credit_note(self, credit_note):
        """Copy all address fields from invoice to credit note."""
        address_prefixes = ("buyer_", "shipping_", "issuer_")
        address_fields = [
            field.name
            for field in self._meta.fields
            if any(field.name.startswith(prefix) for prefix in address_prefixes)
            or field.name == "require_shipment"
        ]
        for field_name in address_fields:
            setattr(credit_note, field_name, getattr(self, field_name))
