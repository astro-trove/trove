"""
Ingest follow-up candidates from Astro-COLIBRI (https://astro-colibri.com/).

Astro-COLIBRI reads the GCN Circulars and the observation reports of an event and
keeps one record per candidate counterpart they name, with its position, aliases,
status, photometry, redshift and classification. For each candidate we:

1. match it to an existing TROVE target (within 2" first, then by TNS name),
   or create a new target,
2. add its names as aliases,
3. add any photometry we don't already have,
4. set its redshift and classification if TROVE has none,
5. post comments (as the "Astro-COLIBRI (Bot)" user) for its report history and
   for any redshift / classification it gave us,
6. run the target post save hook so the target is associated with the event and vetted.

Each query counts against the daily Astro-COLIBRI API quota of the account in
settings.ASTROCOLIBRI_UID, so we make exactly one request per event.
"""

import logging
import math
import re
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from astrocolibri import Client
from astrocolibri.exceptions import AstrocolibriError, AstrocolibriNotFoundError
from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.db import IntegrityError, transaction
from django.utils import timezone
from django_comments.models import Comment
from django_tasks import task
from tom_dataproducts.models import PhotometryReducedDatum
from tom_targets.models import TargetName
from tom_targets.utils import cone_search_filter

from trove_targets.hooks import target_hook_options, target_post_save
from trove_targets.models import Target, distance_from_redshift

logger = logging.getLogger(__name__)

MATCH_RADIUS_ARCSEC = 2.0

# every comment starts with this, so users can see where it came from and what to cite
ASTROCOLIBRI_CREDIT = (
    "Astro-COLIBRI (https://astro-colibri.com/; Reichherzer et al. 2021; Schüssler et al. 2026)"
)
BOT_USERNAME = "astrocolibri-bot"
BOT_FIRST_NAME = "Astro-COLIBRI"
BOT_LAST_NAME = "(Bot)"
COMMENT_MAX_LENGTH = getattr(settings, "COMMENT_MAX_LENGTH", 3000)

# a TNS name, with or without its prefix (e.g., "AT 2025ber", "SN2025abc", "2025ber")
TNS_NAME_REGEX = re.compile(r"^(AT|SN|TDE|FRB|)\s*(\d{4}[a-z]{2,4})$")
# an IAU FRB name, e.g., "FRB 20250206A", which we keep as it is
FRB_NAME_REGEX = re.compile(r"^FRB\s*\d{8}[A-Za-z]+$")

VERDICTS = {
    "reported": "reports it as a new candidate",
    "observed": "observed it, with no conclusion about a link to the event",
    "supports": "supports a link to the event",
    "disfavours": "disfavours a link to the event",
    "rules_out": "rules out a link to the event",
    "retracts": "withdraws its own candidate",
    "assumes": "treats it as the counterpart",
    "confirms": "confirms it as the counterpart",
}
REASONS = {
    "sn_ia": "type Ia supernova",
    "sn_other": "supernova (not type Ia)",
    "cv": "cataclysmic variable",
    "agn": "active galactic nucleus",
    "stellar_flare": "stellar flare",
    "variable_star": "variable star",
    "artefact": "artefact, not a real source",
    "moving_object": "moving object",
    "pre_existing": "existed before the event",
    "redshift_mismatch": "redshift does not match the event",
    "outside_region": "outside the localization of the event",
    "other": "other",
}
RULES = {
    "sn_classification": "a supernova is not the counterpart of a merger",
    "discovered_before_event": "discovered more than 1 h before the event",
    "outside_localisation": "clearly outside the localization of the event",
}
REDSHIFT_SOURCES = {
    "transient": "spectrum of the transient",
    "host_spec": "spectrum of the host galaxy",
    "host_phot": "photometry of the host galaxy",
    "report": "follow-up report",
}


## querying Astro-COLIBRI

def fetch_followup_candidates(event_id):
    """The Astro-COLIBRI follow-up registry for an event, or None if it has no reports yet.

    This is one request against the daily Astro-COLIBRI API quota. Errors other than
    "not found" (no uid, unknown uid, quota used up, server errors) are raised.
    """
    with Client(uid=settings.ASTROCOLIBRI_UID or None) as client:
        try:
            return client.get_followup_candidates(trigger_id=event_id)
        except AstrocolibriNotFoundError:
            logger.info(f"Astro-COLIBRI has no follow-up reports for {event_id}")
            return None


def ingest_event(event_id, lookback_days_nle=10):
    """Query Astro-COLIBRI for one event and ingest all of its candidates.

    Returns the number of candidates processed.
    """
    registry = fetch_followup_candidates(event_id)
    if registry is None:
        return 0

    extraction = registry.get("extraction") or {}
    if extraction.get("pending"):
        logger.info(
            f"Astro-COLIBRI is still reading {extraction['pending']} reports for {event_id}, "
            "more candidates may appear later"
        )

    event_time = _parse_time(registry.get("event_time_utc"))
    candidates = registry.get("candidates") or []
    logger.info(f"Ingesting {len(candidates)} Astro-COLIBRI candidates for {event_id}")
    for cand in candidates:
        try:
            ingest_candidate(cand, event_id, event_time, lookback_days_nle=lookback_days_nle)
        except Exception:
            # one bad candidate shouldn't stop the rest
            logger.exception(f"Failed to ingest Astro-COLIBRI candidate {cand.get('name')} for {event_id}")
    return len(candidates)


@task(queue_name="astrocolibri", priority=settings.PRIORITY_MID, backend=settings.TASK_BACKEND)
def ingest_event_task(event_id, lookback_days_nle=10):
    """django_tasks wrapper around ingest_event"""
    try:
        ingest_event(event_id, lookback_days_nle=lookback_days_nle)
    except AstrocolibriError as error:
        # no uid, unknown uid, quota used up or a server error
        logger.error(f"Astro-COLIBRI query for {event_id} failed: {error}")


## ingesting one candidate

def ingest_candidate(cand, event_id, event_time=None, lookback_days_nle=10):
    """Match or create the TROVE target for one Astro-COLIBRI candidate and add its data.

    Returns the target, or None if the candidate has no position and no matching TNS name.
    """
    with transaction.atomic():
        target, created = match_or_create_target(cand)
        if target is None:
            logger.info(
                f"Skipping Astro-COLIBRI candidate {cand.get('name')}: no position and no TROVE target with its TNS name"
            )
            return None

        n_aliases = add_aliases(target, candidate_names(cand))
        n_phot = add_photometry(target, cand, event_time)
        value_comments, values_changed = update_redshift_and_classification(target, cand)
        if values_changed:
            with target_hook_options(skip_vetting=True):
                target.save()

        comments = []
        if created:
            comments.append(created_comment(cand, event_id))
        comments += history_comments(cand)
        comments += value_comments
        n_comments = post_comments(target, comments)

    logger.info(
        f"Astro-COLIBRI candidate {cand.get('name')} -> {target.name} (created: {created}): "
        f"{n_aliases} new aliases, {n_phot} new photometry points, {n_comments} new comments"
    )

    # only re-vet when something about the target changed. This runs after the
    # transaction above has committed, because vetting and the event association
    # query the target through other database connections
    if created or n_aliases or n_phot or values_changed or n_comments:
        target_post_save(
            target,
            created=True,
            lookback_days_nle=lookback_days_nle,
            known_associated_nle_id=event_id,
        )
    return target


def match_or_create_target(cand):
    """Returns (target, created). The target is None if we can't match or create one.

    A coordinate match within 2" is taken as truth. Otherwise, we match on the TNS
    name (with or without its prefix). Otherwise, we create a new target.
    """
    ra, dec = cand.get("ra"), cand.get("dec")
    has_position = ra is not None and dec is not None

    if has_position:
        target = cone_search_filter(
            Target.objects.all(), ra, dec, MATCH_RADIUS_ARCSEC / 3600.0
        ).order_by("separation").first()
        if target is not None:
            return target, False

    tns_name = candidate_tns_name(cand)
    if tns_name is not None:
        core = TNS_NAME_REGEX.match(tns_name).group(2)
        # same as ingest_tns: strip the prefix off the TROVE name and compare
        target = Target.objects.filter(name__regex=rf"^[^0-9]*{core}$").first()
        if target is not None:
            if has_position:
                logger.warning(
                    f"Astro-COLIBRI candidate {cand.get('name')} matched {target.name} by TNS name, "
                    f"but their positions are more than {MATCH_RADIUS_ARCSEC}\" apart"
                )
            return target, False

    if not has_position:
        return None, False

    target = Target(
        # the Astro-COLIBRI name is still added as an alias
        name=tns_name or candidate_frb_name(cand) or coordinate_name(ra, dec),
        type="SIDEREAL",
        ra=ra,
        dec=dec,
        epoch=2000.0,
    )
    with target_hook_options(skip_vetting=True):
        target.save()
    return target, True


def coordinate_name(ra, dec):
    """A J2000 coordinate name, e.g., J03555673-3434400 for 03:55:56.73 -34:34:40.0

    RA is in hhmmss.ss and Dec in ddmmss.s without the decimal points, truncated
    rather than rounded, following the IAU convention for coordinate names.
    """
    # the small offset keeps floating point error from truncating, e.g., 56.73 to 56.72
    ra_hundredths = math.floor((ra % 360) / 15 * 360000 + 1e-6)
    hours, rest = divmod(ra_hundredths, 360000)
    minutes, hundredths = divmod(rest, 6000)
    sign = "-" if dec < 0 else "+"
    dec_tenths = math.floor(abs(dec) * 36000 + 1e-6)
    degrees, rest = divmod(dec_tenths, 36000)
    arcmin, tenths = divmod(rest, 600)
    return f"J{hours:02d}{minutes:02d}{hundredths:04d}{sign}{degrees:02d}{arcmin:02d}{tenths:03d}"


def candidate_frb_name(cand):
    """The candidate's IAU FRB name as Astro-COLIBRI gives it (e.g., "FRB 20250206A"), or None"""
    if cand.get("name_generated"):
        return None
    name = (cand.get("name") or "").strip()
    return name if FRB_NAME_REGEX.match(name) else None


def candidate_tns_name(cand):
    """The candidate's TNS name without spaces (e.g., "AT2025ber"), or None if it doesn't have one"""
    if cand.get("name_generated"):
        return None
    match = TNS_NAME_REGEX.match((cand.get("name") or "").strip())
    if match is None:
        return None
    return match.group(1) + match.group(2)


def candidate_names(cand):
    """All of the names Astro-COLIBRI knows the candidate by, including a generated name"""
    names = [cand.get("name")] + list(cand.get("aliases") or [])
    return [name.strip() for name in names if name and name.strip()]


def _normalize_name(name):
    return re.sub(r"\s+", "", name).lower()


def add_aliases(target, names):
    """Add names as aliases of the target, skipping ones it already has. Returns the number added."""
    known = {_normalize_name(target.name)} | {
        _normalize_name(alias) for alias in target.aliases.values_list("name", flat=True)
    }
    n_added = 0
    for name in names:
        if _normalize_name(name) in known:
            continue
        known.add(_normalize_name(name))
        try:
            with transaction.atomic():
                TargetName.objects.create(name=name, target=target)
            n_added += 1
        except IntegrityError:
            logger.info(f"{name} is already the name or alias of another target, not adding it to {target.name}")
    return n_added


def add_photometry(target, cand, event_time=None):
    """Add the candidate's lightcurve points that TROVE doesn't have yet. Returns the number added."""
    reports = _reports(cand)
    datums = []
    for point in cand.get("points") or []:
        if point.get("mag") is None:
            # TODO: points with a flux and no magnitude (mostly radio and X-ray) are skipped.
            # PhotometryReducedDatum has a unit field, but TROVE's vetting and plots read
            # brightness as a magnitude everywhere and ignore the unit.
            continue
        if not point.get("filter"):
            continue

        timestamp = _parse_time(point.get("time_utc"))
        if timestamp is None and point.get("t_s") is not None and event_time is not None:
            timestamp = event_time + timedelta(seconds=point["t_s"])
        if timestamp is None:
            continue

        report_id = str(point.get("report_id") or "")
        value = {
            "bandpass": point["filter"][:32],
            "telescope": (point.get("observatory") or "")[:255],
            "source_name": _source_name(point.get("origin"), report_id)[:100],
            "source_location": reports.get(report_id, {}).get("url", "")[:200],
        }
        if point.get("upper_limit"):
            value["limit"] = point["mag"]
        else:
            value["brightness"] = point["mag"]
            value["brightness_error"] = point.get("mag_err")
        datums.append(PhotometryReducedDatum(target=target, timestamp=timestamp, **value))

    if not datums:
        return 0
    # the unique constraints on target, bandpass, timestamp and brightness / limit
    # skip the points we already have; count before and after since bulk_create with
    # ignore_conflicts doesn't say which rows it inserted
    existing = PhotometryReducedDatum.objects.filter(target=target)
    n_before = existing.count()
    PhotometryReducedDatum.objects.bulk_create(datums, ignore_conflicts=True)
    return existing.count() - n_before


def update_redshift_and_classification(target, cand):
    """Set the redshift and classification from Astro-COLIBRI if the target has none.

    Values that Astro-COLIBRI took from the TNS are skipped (ingest_tns handles those),
    as are redshifts given only as a limit or a range. Returns (comments, changed).
    """
    comments = []
    changed = False

    redshift = cand.get("redshift")
    reported = cand.get("redshift_reported") or {}
    if (
        redshift is not None
        and cand.get("redshift_source") != "tns"
        and not reported.get("limit")
        and not reported.get("is_range")
    ):
        source = _redshift_source_text(cand)
        if target.redshift is None:
            target.redshift = redshift
            changed = True
            distance = distance_from_redshift(redshift)
            distance_text = f" (luminosity distance {distance:.1f} Mpc)" if distance is not None else ""
            comments.append(f"{ASTROCOLIBRI_CREDIT}: redshift set to z = {redshift:g}{distance_text}. Source: {source}.")
        elif not math.isclose(target.redshift, redshift, rel_tol=1e-3):
            comments.append(
                f"{ASTROCOLIBRI_CREDIT}: reports redshift z = {redshift:g} (source: {source}). "
                f"TROVE keeps z = {target.redshift:g}."
            )

    classification = (cand.get("classification") or "").strip()
    if classification and cand.get("classification_source") != "tns":
        source = _report_text(cand.get("classification_report_id"), _reports(cand)) or "follow-up report"
        current = (target.classification or "").strip()
        if not current:
            target.classification = classification
            changed = True
            comments.append(f'{ASTROCOLIBRI_CREDIT}: classification set to "{classification}". Source: {source}.')
        elif current.lower() != classification.lower():
            comments.append(
                f'{ASTROCOLIBRI_CREDIT}: reports classification "{classification}" (source: {source}). '
                f'TROVE keeps "{current}".'
            )

    return comments, changed


## comments

def created_comment(cand, event_id):
    reports = _reports(cand)
    report_texts = [_report_text(rid, reports) for rid in cand.get("report_ids") or []]
    reported_in = f" Reported in {', '.join(report_texts)}." if report_texts else ""
    return (
        f'{ASTROCOLIBRI_CREDIT}: target created from candidate "{cand.get("name")}" '
        f'(id {cand.get("id")}) for {event_id}.{reported_in}'
    )


def history_comments(cand):
    """One comment per entry in the candidate's status history"""
    reports = _reports(cand)
    excerpts = {
        str(entry.get("report_id")): entry.get("excerpt")
        for entry in cand.get("timeline") or []
        if entry.get("excerpt")
    }
    comments = []
    for entry in cand.get("history") or []:
        date = _date_text(entry.get("date"))
        status = (entry.get("status") or "unknown").replace("_", " ")
        kind = entry.get("kind")
        rule = entry.get("status_rule")

        if kind == "rule" or (rule and not entry.get("report_id")):
            text = f"{date}, status set to {status} by a rule: {RULES.get(rule, rule or 'unknown rule')}."
        elif kind == "override":
            note = ((cand.get("override") or {}).get("note") or "").strip()
            text = f"{date}, status corrected to {status} by an administrator." + (f" Note: {note}" if note else "")
        else:
            report_id = str(entry.get("report_id") or "")
            observatory = entry.get("observatory") or "unknown observatory"
            verdict = VERDICTS.get(entry.get("verdict"), entry.get("verdict") or "reports on it")
            text = f"{date}, {observatory}, {_report_text(report_id, reports)} {verdict}. Status: {status}."
            reason = entry.get("reason")
            if reason:
                text += f" Reason: {REASONS.get(reason, reason)}."
            if entry.get("contested"):
                text += " The reports disagree."
            if excerpts.get(report_id):
                text += f' Quote: "{excerpts[report_id]}"'
        comments.append(f"{ASTROCOLIBRI_CREDIT}: {text}")
    return comments


def get_bot_user():
    """The user that Astro-COLIBRI comments are posted as. Shown as "Astro-COLIBRI (Bot)"."""
    user, created = User.objects.get_or_create(
        username=BOT_USERNAME,
        defaults={"first_name": BOT_FIRST_NAME, "last_name": BOT_LAST_NAME},
    )
    if created:
        user.set_unusable_password()
        user.save()
    return user


def post_comments(target, texts):
    """Post comments on the target, skipping any with the exact same text. Returns the number posted."""
    if not texts:
        return 0
    content_type = ContentType.objects.get_for_model(target)
    existing = set(
        Comment.objects.filter(
            content_type=content_type, object_pk=str(target.pk)
        ).values_list("comment", flat=True)
    )
    user = None
    n_posted = 0
    for text in texts:
        text = _truncate(text, COMMENT_MAX_LENGTH)
        if text in existing:
            continue
        user = user or get_bot_user()
        Comment.objects.create(
            content_type=content_type,
            object_pk=str(target.pk),
            site_id=settings.SITE_ID,
            user=user,
            user_name=f"{BOT_FIRST_NAME} {BOT_LAST_NAME}",
            comment=text,
            submit_date=timezone.now(),
        )
        existing.add(text)
        n_posted += 1
    return n_posted


## helpers

def _parse_time(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_timezone.utc)
    return parsed


def _date_text(value):
    parsed = _parse_time(value)
    return parsed.strftime("%Y-%m-%d %H:%M UTC") if parsed else "unknown date"


def _reports(cand):
    """Map of report id to its origin ("gcn", "user_report", ...) and URL, from the candidate's timeline"""
    reports = {}
    for entry in cand.get("timeline") or []:
        report_id = str(entry.get("report_id") or "")
        if not report_id:
            continue
        origin = entry.get("origin") or ""
        url = entry.get("url") or ""
        if not url and origin == "gcn" and report_id.isdigit():
            url = f"https://gcn.nasa.gov/circulars/{report_id}"
        reports[report_id] = {"origin": origin, "url": url}
    return reports


def _report_text(report_id, reports):
    """e.g., "GCN 39286 (https://gcn.nasa.gov/circulars/39286)" or "report abc123"

    Reports missing from the timeline are taken to be GCN Circulars if their id is a number.
    Every comment already starts with the Astro-COLIBRI credit, so other reports are just "report <id>".
    """
    report_id = str(report_id or "")
    if not report_id:
        return ""
    report = reports.get(report_id)
    is_gcn = report["origin"] == "gcn" if report else report_id.isdigit()
    label = f"GCN {report_id}" if is_gcn else f"report {report_id}"
    url = report["url"] if report else ""
    if not url and is_gcn and report_id.isdigit():
        url = f"https://gcn.nasa.gov/circulars/{report_id}"
    return f"{label} ({url})" if url else label


def _source_name(origin, report_id):
    if origin == "gcn":
        return f"GCN {report_id}"
    return f"Astro-COLIBRI report {report_id}"


def _redshift_source_text(cand):
    parts = [REDSHIFT_SOURCES.get(cand.get("redshift_source"), "")]
    parts.append(_report_text(cand.get("redshift_report_id"), _reports(cand)))
    return ", ".join(part for part in parts if part) or "follow-up report"


def _truncate(text, max_length):
    if len(text) <= max_length:
        return text
    return text[: max_length - 4] + ' ..."' if text.endswith('"') else text[: max_length - 3] + "..."
