import datetime
import logging
import time
import warnings

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import mail_admins
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone

from .base.models import AbstractRecurringUserPlan
from .signals import account_automatic_renewal
from .utils import slot_open_day_delta

User = get_user_model()
logger = logging.getLogger("plans.tasks")


def get_active_plans():
    return (
        User.objects.select_related("userplan")
        .filter(userplan__active=True)
        .exclude(userplan__expire=None)
    )


_CLAIM_PINNED_FIELDS = (
    "last_renewal_attempt",
    "payment_provider",
    "token",
    "pricing_id",
    "amount",
    "currency",
)


def _claim_renewal_attempt(recurring):
    """Atomically claim one renewal attempt against concurrent task runs.

    Two overlapping runs can both select the same account before either
    records its attempt -- and then both charge. The claim is a
    compare-and-swap: record the attempt only if ``last_renewal_attempt``
    still holds the value this run selected. A single conditional UPDATE is
    atomic on every backend, so exactly one run wins; the loser skips the
    account without touching the payment provider.

    The claim also requires the account to still be what the run selected: a
    throttled run charges its accounts one by one long after it loaded them,
    and a member who renewed meanwhile (paid by hand, a held payment cleared)
    or whose renewal was disarmed must not be charged from that selection.
    Neither may one who switched the payment method or the renewal terms:
    receivers charge the selected provider, token and amount and save the
    selected instance back over the member's change. Such an account is
    skipped and charged on the next run, from its current terms.
    """
    model = type(recurring)
    user_plan_model = model._meta.get_field("user_plan").related_model
    # Exists, not a ``user_plan__expire`` join: a join turns the UPDATE into
    # ``WHERE id IN (SELECT ...)``, which PostgreSQL does not re-check after a
    # lock wait, so two overlapping claims could both win.
    same_expire = Exists(
        user_plan_model.objects.filter(
            pk=OuterRef("user_plan_id"), expire=recurring.user_plan.expire
        )
    )
    unchanged = model.objects.filter(
        same_expire,
        pk=recurring.pk,
        renewal_triggered_by=AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.TASK,
        token_verified=True,
    )
    for field in _CLAIM_PINNED_FIELDS:
        value = getattr(recurring, field)
        unchanged = unchanged.filter(
            **({f"{field}__isnull": True} if value is None else {field: value})
        )
    claimed_at = timezone.now()
    claimed = bool(unchanged.update(last_renewal_attempt=claimed_at))
    if claimed:
        # Keep the in-memory instance in sync with the row it just claimed.
        # Renewal receivers save this instance (create_renew_order stores the
        # recalculated tax with a full save); a stale value here would write
        # the pre-claim timestamp back, un-recording the attempt -- the task
        # then retried the same account on every run (hourly card-banging in
        # production on 2026-08-19).
        recurring.last_renewal_attempt = claimed_at
    return claimed


def autorenew_account(
    providers=None, throttle_seconds=0, catch_exceptions=False, dry_run=False
):
    logger.info("Started automatic account renewal")
    PLANS_AUTORENEW_SCHEDULE = getattr(settings, "PLANS_AUTORENEW_SCHEDULE", None)
    PLANS_AUTORENEW_BEFORE_DAYS = getattr(settings, "PLANS_AUTORENEW_BEFORE_DAYS", 0)
    PLANS_AUTORENEW_BEFORE_HOURS = getattr(settings, "PLANS_AUTORENEW_BEFORE_HOURS", 0)

    accounts_to_check = User.objects.select_related(
        "userplan", "userplan__recurring"
    ).filter(
        userplan__recurring__renewal_triggered_by=AbstractRecurringUserPlan.RENEWAL_TRIGGERED_BY.TASK,
        userplan__recurring__token_verified=True,
    )

    if PLANS_AUTORENEW_SCHEDULE is not None:
        if PLANS_AUTORENEW_BEFORE_DAYS or PLANS_AUTORENEW_BEFORE_HOURS:
            logger.warning(
                "PLANS_AUTORENEW_SCHEDULE is set, ignoring PLANS_AUTORENEW_BEFORE_DAYS and PLANS_AUTORENEW_BEFORE_HOURS"
            )
        now_dt = timezone.now()
        q = Q()
        max_renew_after = getattr(
            settings,
            "PLANS_AUTORENEW_MAX_DAYS_AFTER_EXPIRY",
            datetime.timedelta(days=30),
        )
        # ``expire`` is a DateField, so slot bookkeeping is day-granular by
        # nature and stays on the calendar: each schedule entry's slot opens
        # ``slot_open_day_delta`` whole days before the expiration date, and
        # an entry fires only when no attempt has happened since its slot
        # opened -- i.e. the local date of ``last_renewal_attempt`` lies
        # strictly before the slot's opening date. An attempt can only happen
        # while some slot is open, so this single timestamp also blocks every
        # older slot, and whole-day arithmetic keeps both comparison sides
        # midnight-exact on every backend (the strictly-before condition is
        # expressed as "on or before the previous day" because backends
        # disagree on date-vs-midnight tie-breaking). The timestamp
        # arithmetic this replaces read ``expire`` with two different clocks
        # (the current time zone in the window, the connection time zone in
        # the guard), and inside the gap between them a frequently-scheduled
        # task re-charged the same account once per run -- three attempts per
        # slot in production, for months.
        for schedule in PLANS_AUTORENEW_SCHEDULE:
            day_before_slot_opens = datetime.timedelta(
                days=slot_open_day_delta(schedule) + 1
            )
            q |= Q(
                Q(userplan__recurring__last_renewal_attempt__isnull=True)
                | Q(
                    userplan__recurring__last_renewal_attempt__date__lte=F(
                        "userplan__expire"
                    )
                    - day_before_slot_opens
                ),
                userplan__expire__lte=timezone.localdate(now_dt + schedule),
                userplan__expire__gte=timezone.localdate(
                    now_dt + schedule - max_renew_after
                ),
            )
        accounts_for_renewal = accounts_to_check.filter(q).distinct()
    else:
        warnings.warn(
            "PLANS_AUTORENEW_BEFORE_DAYS and PLANS_AUTORENEW_BEFORE_HOURS are deprecated "
            "and will be removed in a future version. "
            "Please use PLANS_AUTORENEW_SCHEDULE instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        accounts_for_renewal = accounts_to_check.filter(
            userplan__expire__lt=timezone.now()
            + datetime.timedelta(
                days=PLANS_AUTORENEW_BEFORE_DAYS, hours=PLANS_AUTORENEW_BEFORE_HOURS
            ),
        )

    if providers:
        accounts_for_renewal = accounts_for_renewal.filter(
            userplan__recurring__payment_provider__in=providers
        )

    logger.info(f"{accounts_for_renewal.count()} accounts to be renewed.")

    accounts_for_renewal = accounts_for_renewal.all()

    if dry_run:
        logger.info("Dry run mode: No changes will be made.")
        for user in accounts_for_renewal:
            logger.info(f"DRY RUN: Would renew user {user.pk} ({user.email})")
            if hasattr(user, "userplan") and not user.userplan.is_active():
                logger.info(
                    f"DRY RUN: Would activate userplan for user {user.pk} ({user.email})"
                )
            logger.info(
                f"DRY RUN: Would send account_automatic_renewal signal for user {user.pk} ({user.email})"
            )
        return accounts_for_renewal

    renewed_accounts = []
    # Throttle before the claim, so it re-checks the account right before the
    # charge; a skipped account sent nothing, so the next one doesn't wait.
    throttle = bool(throttle_seconds)
    for user in accounts_for_renewal:
        if throttle:
            time.sleep(throttle_seconds)
        throttle = bool(throttle_seconds)
        if hasattr(user, "userplan") and hasattr(user.userplan, "recurring"):
            if not _claim_renewal_attempt(user.userplan.recurring):
                logger.info(
                    f"Renewal of user {user.pk} already claimed by a concurrent "
                    "run or no longer due, skipping"
                )
                throttle = False
                continue
        if catch_exceptions:
            try:
                account_automatic_renewal.send(sender=None, user=user)
            except Exception as e:
                logger.error(
                    f"Error renewing account for user {user.pk} ({user.email}): {e}",
                    exc_info=True,
                )
                subject = f"Failed to renew account for user {user.pk} ({user.email})"
                message = f"""
                An error occurred while trying to automatically renew the account for user:
                User ID: {user.pk}
                User email: {user.email}

                Error details:
                {e}
                """
                mail_admins(subject, message, fail_silently=True)
        else:
            account_automatic_renewal.send(sender=None, user=user)
        renewed_accounts.append(user)
    return renewed_accounts


def expire_account():
    logger.info("Started account expiration")

    expired_accounts = get_active_plans().filter(
        userplan__expire__lt=timezone.localdate()
    )

    for user in expired_accounts.all():
        user.userplan.expire_account()

    notifications_days_before = getattr(settings, "PLANS_EXPIRATION_REMIND", [])

    if notifications_days_before:
        days = map(
            lambda x: timezone.localdate() + datetime.timedelta(days=x),
            notifications_days_before,
        )
        for user in User.objects.select_related("userplan").filter(
            userplan__active=True, userplan__expire__in=days
        ):
            user.userplan.remind_expire_soon()
