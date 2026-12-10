"""
Asynchronous tasks for (1) querying public services that takes a long time,
(2) vetting all candidates, and (3) associating targets with NLEs.
"""

import logging
import time
from datetime import datetime, timedelta

import numpy as np
from candidate_vetting.vet import run_mpc
from django.conf import settings
from django.db.models import OuterRef, Q, Subquery
from django.utils import timezone
from django_tasks import task

from tom_dataproducts.models import PhotometryReducedDatum
from tom_dataproducts.tasks import atlas_query
from tom_nonlocalizedevents.models import NonLocalizedEvent

from trove_nonlocalizedevents.healpix_utils import (
    create_candidates_from_targets,
    get_target_ids_in_prob_credible_region,
)
from trove_targets.models import Target

from scoring.phot_method import PHOT_METHOD_KILONOVASCORER, get_phot_method

logger = logging.getLogger(__name__)

## tasks
async_atlas_query = atlas_query.using(
    queue_name="atlas_fphot",
    priority=settings.PRIORITY_LOW,
    backend=settings.TASK_BACKEND
)


@task(queue_name="mpc", priority=settings.PRIORITY_MID, backend=settings.TASK_BACKEND)
def async_mpc(target_id: int, *args, **kwargs) -> None:
    run_mpc(target_id, *args, **kwargs)


@task(queue_name="vet_multi", priority=settings.PRIORITY_HIGH, backend=settings.TASK_BACKEND)
def async_vet(
    target_ids: list,
    nle_event_id: str,
    vetting_mode: str,
    phot_method: str = None,
    *args, **kwargs,
) -> None:

    # import within function to avoid circular import error
    from .unified_scorer import score, vet_basic

    # Adds KN scoring for vet all and vetting individual candidates
    extra = {"phot_method": phot_method} if vetting_mode == "KN" and phot_method else {}

    if vetting_mode == "basic":
        for ti in target_ids:
            vet_basic(target_id=ti)
    else:
        for ti in target_ids:
            score(
                target_id=ti,
                nonlocalized_event_name=nle_event_id,
                em_model_name=vetting_mode,
                **extra
            )

@task(queue_name="associate_targets", priority=settings.PRIORITY_HIGH, backend=settings.TASK_BACKEND)
def async_associate_targets_nle(
    target_ids: list,
    nle_id: str,
    first_det_tmin: float,
    first_det_tmax: float,
    snr_min: float,
    atlas_snr_min: float,
    *args, **kwargs,
) -> None:

    nle = NonLocalizedEvent.objects.filter(id=nle_id)[0]
    seq = nle.sequences.last()
    try:
        nle_time = datetime.strptime(seq.details["time"], "%Y-%m-%dT%H:%M:%S.%f%z")
    except ValueError:
        nle_time = datetime.strptime(seq.details["time"], "%Y-%m-%dT%H:%M:%S.%f")

    logger.info(f"\nNLE is {nle}, NLE sequence time is {nle_time}")

    det_window_start = nle_time + timedelta(days=first_det_tmin)
    det_window_end   = nle_time + timedelta(days=first_det_tmax)       

    # query for non-zero mags/mag errors
    phot_qs = PhotometryReducedDatum.objects.filter(
        target=OuterRef("pk"),
        brightness__isnull=False,
        brightness_error__isnull=False,
    )
    # add on filter for SNR
    if snr_min > 0:
        brightness_error_max = 2.5/np.log(10)/snr_min
        phot_qs = phot_qs.filter(brightness_error__lte=brightness_error_max)
    # add on filter for SNR for ATLAS forced phot
    if atlas_snr_min > 0:
        atlas_brightness_error_max = 2.5/np.log(10)/atlas_snr_min
        phot_qs = phot_qs.exclude(
            Q(source_name__in=["ATLAS", "ATLAS FP"])
            & Q(brightness_error__gt=atlas_brightness_error_max)
        )
    # subquery for getting the first detection
    first_det_subquery = Subquery(
        phot_qs.order_by("timestamp").values("timestamp")[:1]
    )
    # combine all the queries
    targets = (
        Target.objects
        .filter(
            id__in=target_ids,
        )
        .annotate(first_qualifying_det=first_det_subquery)
        .filter(
            first_qualifying_det__gt=det_window_start,
            first_qualifying_det__lt=det_window_end,
        )
        .order_by("name")
    )

    target_ids = targets.values_list("id", flat=True)
    # build + issue logger message
    logger_msg = (
        f"Found {len(target_ids)} created after {det_window_start}, with first "+
        f"detection within the [{det_window_start}, {det_window_end}] window"
    )
    if snr_min > 0:
        logger_msg += f" and with first detection SNR > {snr_min}"
    if atlas_snr_min > 0:
        logger_msg += f" (and SNR > {atlas_snr_min} for ATLAS forced photometry)"
    logger_msg += "\n"
    logger.info(logger_msg)

    # loop through targets
    _ = create_candidates_from_targets(
        seq,
        prob=settings.SKYMAP_PROB_CONTOUR,
        target_ids=target_ids
    )

## task which itself enqueues tasks
@task(queue_name="spawn_associate_targets", priority=settings.PRIORITY_HIGH, backend=settings.TASK_BACKEND)
def spawn_async_associate_targets_nle(
        nle_id: str,
        first_det_tmin: float,
        first_det_tmax: float,
        snr_min: float,
        *args, **kwargs,
) -> None:
    """Asychronously attempt to associate targets with an NLE, if they pass criteria"""
    # get NLE sequence
    nle = NonLocalizedEvent.objects.filter(id=nle_id)[0]
    seq = nle.sequences.last()

    # get targets within the localization region
    # this first step can be time-consuming, so we put it in this async task...
    logger.info("Getting targets in the "+
                f"{settings.SKYMAP_PROB_CONTOUR*100:.0f}% localization "+
                f"region of {nle.event_id}")
    tids = get_target_ids_in_prob_credible_region(
        seq,
        prob=settings.SKYMAP_PROB_CONTOUR,
        tdelta=first_det_tmin,
    )
    tids_ls = [tid[0] for tid in list(tids)]
    logger.info(f"Found {len(tids_ls)} targets in localization region")

    # ... which itself spawns new tasks
    # enqueue tasks for each target
    async_associate_targets_nle.enqueue(
        target_ids=tids_ls,
        nle_id=nle.id,
        first_det_tmin=first_det_tmin,
        first_det_tmax=first_det_tmax,
        snr_min=snr_min
    )


## functions which enqueue tasks
def vet_multi_async(
        eventcandidates,
        nle,
        vetting_mode,
        phot_method=None,
        started_by=None,
        run_kind="all",
) -> None:
    """`run_kind` records which button started the run; the progress cards
    report on any of them."""
    ecs = list(eventcandidates)
    run_started = timezone.now().isoformat()

    phot_method = phot_method or get_phot_method()

    if vetting_mode == "KN" and phot_method == PHOT_METHOD_KILONOVASCORER:
        # Sorting candidates by distance so that the grid stays in cache for
        # at least a few candidates
        from scoring.scoring import get_eventcandidate_default_distance

        def _dist(ec):
            try:
                d, _ = get_eventcandidate_default_distance(ec.target_id, nle.event_id)
                return float(d) if np.isfinite(d) and d > 0 else float("inf")
            except Exception:
                return float("inf")

        t0 = time.time()
        ecs.sort(key=_dist)
        logger.info("ordered %d candidate(s) by distance for grid grouping in %.1fs",
                    len(ecs), time.time() - t0)

    for ec in ecs:
        async_vet.enqueue(
            target_ids=[ec.target_id],
            nle_event_id=nle.event_id,
            vetting_mode=vetting_mode,
            phot_method=phot_method,
            run_started=run_started,
            started_by=started_by,
            run_kind=run_kind,
        )

def associate_targets_with_nle_async_spawn(
        nle,
        first_det_tmin,
        first_det_tmax,
        snr_min,
        atlas_snr_min,
) -> None:
    """Wrapper-esque function which enqueues a task which then itself enqueues (spawns)
    tasks for associating targets with an NLE."""
    spawn_async_associate_targets_nle.enqueue(
            nle.id,
            first_det_tmin,
            first_det_tmax,
            snr_min,
            atlas_snr_min,
    )
