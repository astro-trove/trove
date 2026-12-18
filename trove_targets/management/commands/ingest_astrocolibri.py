"""
This management command queries Astro-COLIBRI for the follow-up candidates of
GW events and ingests them into TROVE. See trove_targets/astrocolibri.py.

Each event is one request against the daily Astro-COLIBRI API quota.
"""
import argparse

from astrocolibri.exceptions import (
    AstrocolibriAuthError,
    AstrocolibriError,
    AstrocolibriRateLimitError,
)
from django.core.management.base import BaseCommand

from trove_targets.astrocolibri import ingest_event, ingest_event_task
from trove_targets.management.commands.query_antares_gw import get_active_gw_events

import logging
logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = (
        "Query Astro-COLIBRI for follow-up candidates of one event (--event-id) "
        "or of all active GW events in TROVE, and ingest them"
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--event-id",
            help="Only query this event (e.g., S250206dm). Default: all active GW events.",
            type=str,
            default=None,
        )
        parser.add_argument(
            "--lookback-days-nle",
            help="Consider nonlocalized events active if event was discovered at MOST "
            "this many days ago. POSITIVE number expected.",
            type=float,
            default=10,
        )
        parser.add_argument(
            "--async-processing",
            help="Queue one task per event (default) instead of ingesting in this process",
            action=argparse.BooleanOptionalAction,
            default=True,
        )

    def handle(self, event_id=None, lookback_days_nle=10, async_processing=True, **kwargs):
        if event_id:
            event_ids = [event_id]
        else:
            event_ids = get_active_gw_events(lookback_days=lookback_days_nle)
        logger.info(f"Querying Astro-COLIBRI for follow-up candidates of {len(event_ids)} events")

        for eid in event_ids:
            if async_processing:
                ingest_event_task.enqueue(eid, lookback_days_nle=lookback_days_nle)
                logger.info(f"Queued Astro-COLIBRI ingestion for {eid}")
                continue

            try:
                n_candidates = ingest_event(eid, lookback_days_nle=lookback_days_nle)
            except (AstrocolibriAuthError, AstrocolibriRateLimitError) as error:
                # every other request would fail the same way
                logger.error(f"Stopping Astro-COLIBRI queries at {eid}: {error}")
                break
            except AstrocolibriError as error:
                logger.error(f"Astro-COLIBRI query for {eid} failed: {error}")
                continue
            logger.info(f"Processed {n_candidates} Astro-COLIBRI candidates for {eid}")
