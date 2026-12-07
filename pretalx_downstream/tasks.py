import datetime as dt
import hashlib
import json
from contextlib import suppress
from logging import getLogger
from xml.etree.ElementTree import ParseError

import dateutil.parser
import urllib3
from django.db import transaction
from django.db.utils import IntegrityError
from django.utils.timezone import now
from django.utils.translation import gettext_lazy as _
from django_scopes import scope, scopes_disabled

from pretalx.celery_app import app
from pretalx.event.models import Event
from pretalx.person.models import SpeakerProfile, User
from pretalx.schedule.domain.release import freeze_schedule
from pretalx.schedule.models import Room, Schedule, TalkSlot
from pretalx.submission.models import (
    Submission,
    SubmissionStates,
    SubmissionType,
    Track,
)

from .models import ImportedSubmission, UpstreamResult

logger = getLogger("pretalx_downstream")

SYNC_ERRORS = (
    AttributeError,
    KeyError,
    OSError,
    ParseError,
    RuntimeError,
    ValueError,
    urllib3.exceptions.HTTPError,
)


def get_last_sync(event):
    value = event.settings.downstream_last_sync or event.settings.upstream_last_sync
    if not value:
        return None
    return dt.datetime.fromisoformat(value)


@app.task(name="pretalx_downstream.refresh_upstream_schedule")
def task_refresh_upstream_schedule(event_slug):
    # signals.py top-imports this module, so anything we top-import here ends
    # up running at app load (web process startup). defusedxml.ElementTree
    # pulls in ~14 ms of XML machinery — keep it inline so it only loads when
    # the celery task actually fires.
    import defusedxml.ElementTree  # noqa: PLC0415 -- slow import

    with scopes_disabled():
        event = Event.objects.get(slug__iexact=event_slug)
    with scope(event=event):
        logger.info("processing %s", event.slug)
        url = event.settings.downstream_upstream_url
        if not url:
            raise RuntimeError(
                _(
                    "The pretalx-downstream plugin is installed for {event_slug}, but no upstream URL was configured."
                ).format(event_slug=event_slug)
            )

        response = urllib3.request("GET", url, timeout=30)
        if response.status != 200:
            raise RuntimeError(
                _(
                    "Could not retrieve upstream schedule for {event_slug}, received {response} response."
                ).format(event_slug=event_slug, response=response.status)
            )

        content = response.data.decode("utf-8", errors="replace")
        last_result = event.upstream_results.order_by("-timestamp").first()
        m = hashlib.sha256()
        m.update(response.data)
        current_result = m.hexdigest()

        if last_result:
            logger.debug("last known checksum: %s", last_result.checksum)
            logger.debug("checksum now: %s", current_result)

            if current_result == last_result.checksum:
                event.settings.downstream_last_sync = now()
                return

        root = defusedxml.ElementTree.fromstring(content)
        schedule_version = root.find("version").text

        if event.settings.downstream_discard_after:
            schedule_version = schedule_version.split(
                event.settings.downstream_discard_after
            )[0]

        logger.debug("Found schedule version '%s'", schedule_version)

        release_new_version = (
            not event.current_schedule
            or schedule_version != event.current_schedule.version
        )
        logger.debug("release_new_version=%s", release_new_version)
        changes, schedule = process_frab(
            root, event, release_new_version=release_new_version
        )
        UpstreamResult.objects.create(
            event=event, schedule=schedule, changes=json.dumps(changes), content=content
        )
        event.settings.downstream_last_sync = now()
        logger.info("refreshed schedule of %s", event.slug)


@transaction.atomic()
def process_frab(root, event, release_new_version):
    """Take an xml document root and an event, and releases a schedule with the
    data from the xml document.
    """

    changes = {}
    for day in root.findall("day"):
        for rm in day.findall("room"):
            guid = rm.attrib.get("guid")
            if guid:
                room, _created = Room.objects.get_or_create(
                    event=event, guid=guid, defaults={"name": rm.attrib["name"]}
                )
            else:
                room, _created = Room.objects.get_or_create(
                    event=event, name=rm.attrib["name"]
                )
            for talk in rm.findall("event"):
                changes.update(_create_talk(talk=talk, room=room, event=event))

    schedule = None
    if release_new_version:
        schedule_version = root.find("version").text

        if event.settings.downstream_discard_after:
            schedule_version = schedule_version.split(
                event.settings.downstream_discard_after
            )[0]

        try:
            freeze_schedule(event.wip_schedule, schedule_version, notify_speakers=False)
            schedule = event.schedules.get(version=schedule_version)
        except (RuntimeError, Schedule.DoesNotExist) as e:
            raise RuntimeError(
                _(
                    'Could not import "{event}" schedule version "{version}": {error}.'
                ).format(event=event.name, version=schedule_version, error=e)
            ) from e

        schedule.talks.update(is_visible=True)
        first_talk = schedule.talks.order_by("start").first()
        last_talk = schedule.talks.order_by("-end").first()
        if first_talk and last_talk:
            event.date_from = first_talk.start.date()
            event.date_to = last_talk.end.date()
            event.save()
    return changes, schedule


def _create_user(name, event):
    user, _ = User.objects.get_or_create(
        email=f"{name[:110]}@localhost".lower(), defaults={"name": name[:120]}
    )
    profile, _ = SpeakerProfile.objects.get_or_create(user=user, event=event)
    return profile


def _get_changes(talk, optout, sub, fallback_locale=None):
    changes = {}
    language = talk.find("language")
    change_tracking_data = {
        "title": talk.find("title").text,
        "do_not_record": optout,
        "content_locale": (
            language.text
            if language is not None and language.text
            else fallback_locale or "en"
        ),
    }
    for key in ("description", "abstract"):
        try:
            change_tracking_data[key] = talk.find(key).text
        except AttributeError:
            change_tracking_data[key] = ""
    if talk.find("subtitle").text:
        change_tracking_data["description"] = (
            talk.find("subtitle").text + "\n" + change_tracking_data["description"]
        ).strip()

    for key, value in change_tracking_data.items():
        if getattr(sub, key) != value:
            changes[key] = {"old": getattr(sub, key), "new": value}
            setattr(sub, key, value)
    return changes


def _create_unused_submission(event, code, defaults, taken):
    if not taken and len(code) <= 16:
        try:
            sub, created = Submission.objects.get_or_create(
                event=event, code=code, defaults=defaults
            )
        except IntegrityError:
            created = False
        if created:
            return sub

    return Submission.objects.create(event=event, **defaults)


def _get_or_create_submission(*, event, upstream_id, sub_type):
    defaults = {"submission_type": sub_type, "state": SubmissionStates.CONFIRMED}

    mapping = ImportedSubmission.objects.filter(
        event=event, upstream_id=upstream_id
    ).first()
    if mapping:
        return mapping.submission, False

    existing = Submission.objects.filter(event=event, code=upstream_id).first()

    try:
        with transaction.atomic():
            sub = _create_unused_submission(
                event, upstream_id, defaults, taken=existing is not None
            )
            ImportedSubmission.objects.create(
                event=event, upstream_id=upstream_id, submission=sub
            )
    except IntegrityError:  # pragma: no cover -- race condition
        mapping = ImportedSubmission.objects.get(event=event, upstream_id=upstream_id)
        return mapping.submission, False
    return sub, True


def _create_talk(*, talk, room, event):
    date = talk.find("date").text
    start = dateutil.parser.parse(date + " " + talk.find("start").text)
    hours, minutes = talk.find("duration").text.split(":")
    duration = dt.timedelta(hours=int(hours), minutes=int(minutes))
    duration_in_minutes = duration.total_seconds() / 60
    try:
        end = dateutil.parser.parse(date + " " + talk.find("end").text)
    except AttributeError:
        end = start + duration
    sub_type = SubmissionType.objects.filter(
        event=event, name=talk.find("type").text, default_duration=duration_in_minutes
    ).first()

    if not sub_type:
        sub_type = SubmissionType.objects.create(
            name=talk.find("type").text or "default",
            event=event,
            default_duration=duration_in_minutes,
        )

    track = None
    if talk.find("track").text:
        tracks = Track.objects.filter(
            event=event, name__icontains=talk.find("track").text
        )
        track = [t for t in tracks if str(t.name) == talk.find("track").text]

        if track:
            track = track[0]
        else:
            track = Track.objects.create(name=talk.find("track").text, event=event)

    optout = False
    with suppress(AttributeError):
        optout = talk.find("recording").find("optout").text == "true"

    sub, created = _get_or_create_submission(
        event=event, upstream_id=talk.attrib["id"], sub_type=sub_type
    )

    sub.submission_type = sub_type
    if track:
        sub.track = track

    changes = _get_changes(talk, optout, sub, fallback_locale=event.locale)
    sub.save()
    if created:
        sub.log_action("pretalx_downstream.submission.create", orga=True)
    elif changes:
        sub.log_action(
            "pretalx_downstream.submission.update",
            orga=True,
            old_data={key: change["old"] for key, change in changes.items()},
            new_data={key: change["new"] for key, change in changes.items()},
        )

    persons = talk.find("persons")
    if persons:
        for person in persons.findall("person"):
            if person.text and person.text.strip():
                user = _create_user(person.text.strip(), event)
                sub.speakers.add(user)

    slot, _ = TalkSlot.objects.get_or_create(
        submission=sub, schedule=event.wip_schedule, defaults={"is_visible": True}
    )
    slot.room = room
    slot.is_visible = True
    slot.start = start
    slot.end = end
    slot.save()
    if not created and changes:
        return {sub.code: changes}
    return {}
