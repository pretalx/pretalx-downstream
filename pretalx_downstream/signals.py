import datetime as dt
from logging import getLogger

from django.db.models import Count
from django.dispatch import receiver
from django.utils.timezone import now
from django.utils.translation import gettext_lazy as _
from django_scopes import scope, scopes_disabled

from pretalx.common.models.settings import hierarkey
from pretalx.common.signals import activitylog_display, periodic_task
from pretalx.event.models import Event
from pretalx.orga.signals import event_copy_data

from .models import UpstreamResult
from .tasks import get_last_sync, task_refresh_upstream_schedule

logger = getLogger("pretalx_downstream")

hierarkey.add_default("downstream_interval", 15, int)
hierarkey.add_default("downstream_checking_time", "event")


def _refresh_event(event, _now):
    if not event.settings.downstream_upstream_url:
        return

    if not _now < (event.datetime_to + dt.timedelta(days=1)):
        return

    if not (
        event.settings.downstream_checking_time == "always"
        or event.datetime_from < _now
    ):
        return

    try:
        interval = int(event.settings.downstream_interval)
    except TypeError:
        interval = 5

    interval = dt.timedelta(minutes=interval)
    last_pulled = get_last_sync(event)

    if not last_pulled or _now - last_pulled > interval:
        task_refresh_upstream_schedule.apply_async(
            kwargs={"event_slug": event.slug}, ignore_result=True
        )


def _clean_up_results():
    with scopes_disabled():
        crowded_events = (
            UpstreamResult.objects.values("event")
            .annotate(result_count=Count("id"))
            .filter(result_count__gt=3)
            .values_list("event", flat=True)
        )
        for event_id in crowded_events:
            results = UpstreamResult.objects.filter(event_id=event_id)
            keep = list(results.order_by("-timestamp").values_list("pk", flat=True)[:3])
            results.exclude(pk__in=keep).delete()


@receiver(periodic_task, dispatch_uid="pretalx_downstream_periodic_task")
def refresh_upstream_schedule(sender, request=None, **kwargs):
    _now = now()
    events = Event.objects.with_plugin("pretalx_downstream").filter(
        date_to__gte=_now.date() - dt.timedelta(days=30)
    )
    for event in events:
        with scope(event=event):
            try:
                _refresh_event(event, _now)
            except Exception:  # noqa: BLE001 -- one broken event must not stop the others
                logger.exception(
                    "Could not refresh upstream schedule of %s", event.slug
                )
    _clean_up_results()


@receiver(event_copy_data, dispatch_uid="pretalx_downstream_copy_data")
def clear_copied_sync_state(sender, **kwargs):
    sender.settings.delete("downstream_last_sync")
    sender.settings.delete("upstream_last_sync")


@receiver(activitylog_display, dispatch_uid="pretalx_downstream_activitylog_display")
def activitylog_display_receiver(sender, activitylog, **kwargs):
    names = {
        "pretalx_downstream.settings.update": _(
            "The upstream sync settings have been modified."
        ),
        "pretalx_downstream.submission.create": _(
            "The session has been imported from the upstream schedule."
        ),
        "pretalx_downstream.submission.update": _(
            "The session has been updated from the upstream schedule."
        ),
    }
    return names.get(activitylog.action_type)
