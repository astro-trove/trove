import functools
from datetime import datetime
from typing import List, Literal

import django_comments
import numpy as np
from astropy.coordinates import angular_separation
from astropy.time import Time, TimezoneInfo
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from django.utils import timezone
from django_comments.abstracts import COMMENT_MAX_LENGTH
from django_comments.signals import comment_was_posted
from ninja import Router, Schema
from ninja.orm import create_schema
from ninja.errors import HttpError
from tom_nonlocalizedevents.models import EventCandidate
from tom_targets.models import TargetExtra, TargetName
from tom_targets.permissions import targets_for_user
from tom_targets.utils import cone_search_filter
from trove_targets.models import Target
from trove_targets.hooks import target_hook_options
from trove_targets.tasks import async_target_post_save
from tom_dataproducts.models import PhotometryReducedDatum

from candidate_vetting.api import _to_records
from candidate_vetting.public_catalogs.static_catalogs import AllWise
from candidate_vetting.vet import (
    AGN_CATALOGS,
    GALAXY_CATALOGS,
    HOST_DF_COLMAP_INVERSE,
    PS_CATALOGS,
    agn_association_2d,
    host_association,
    point_source_association,
)
from scoring.dynamic_catalogs import UserGalaxy
from scoring.util import _host_galaxy_rows
from scoring.vet_phot import cached_basic_light_curve_metrics

router = Router()

class PhotometrySchema(Schema):
    jd: float
    telescope: str
    filter: str
    magnitude: float = None
    error: float = None
    limit: float = None
    
class UploadTargetSchema(Schema):
    name: str
    ra: float
    dec: float
    permissions: Literal["PUBLIC"] = "PUBLIC"
    type: str = "SIDEREAL"
    epoch: int = 2000
    photometry: List[PhotometrySchema] = None

def _save_target(payload:UploadTargetSchema):
    
    payload_dict = payload.dict()

    # delete the photometry and clean the photometry dictionary
    # to remove unset values
    del payload_dict["photometry"]
    phot = payload.photometry
    
    # now save the target if it doesn't exist already
    target = cone_search_filter(
        Target.objects.all(),
        payload_dict["ra"],
        payload_dict["dec"],
        2/3600, # radius, 2 arcsec converted to degrees
    ).order_by("separation").first()
    if target is None:
        target = Target(**payload_dict)
        target.full_clean(validate_unique=False)
        with target_hook_options(skip_vetting=True):
            target.save()
    
    # add the alias from this name, if needed
    name = payload_dict["name"]
    if name != target.name and not TargetName.objects.filter(name=name).exists():
        target.aliases.create(name=name)
    
    # then save the photometry, if provided
    if phot is not None:
        uploaded_phot = []
        for d in phot:
            d = d.dict(exclude_unset=True)
            jd = d.pop("jd")
            time = Time(
                jd,
                format="jd",
                scale="utc"
            ).to_datetime(
                timezone=TimezoneInfo()
            )
            source = d.pop("telescope")

            value = {
                "source_name":source,
                "telescope":source,
                "bandpass":d.get("filter"),
            }
            if "magnitude" in d:
                value["brightness"] = d.pop("magnitude")
            elif "limit" in d:
                value["limit"] = d.pop("limit")

            if "error" in d:
                value["brightness_error"] = d.pop("error")
            

            uploaded_phot.append(
                PhotometryReducedDatum(
                    target=target,
                    timestamp=time,
                    **value
                )
            )
            

        PhotometryReducedDatum.objects.bulk_create(
            uploaded_phot, ignore_conflicts=True
        )
                 
    # run the target post save hook
    async_target_post_save.enqueue(target.id)

    return target

@router.post("/upload")
def upload_target(request, payload: List[UploadTargetSchema]):
    """
    API Endpoint to upload new targets and data. See the UploadTargetSchema
    and PhotometrySchema for the format of the payload argument.

    *Example:*

    DON'T FORGET to change <api_token> to your API token, found on your TROVE user profile page!
    
    To upload a target without photometry

    ```
    curl -X 'POST'   'https://trove.as.arizona.edu/api/target/upload'   -H 'accept: */*'   -H 'Content-Type: application/json' -H 'Authorization: Bearer <api_token>'  -d '[
      {
        "name": "test",
        "ra": 0,
        "dec": 0
      }
    ]'
    ```
    
    To upload a target with photometry:

    ```
    curl -X 'POST'   'https://trove.as.arizona.edu/api/target/upload'   -H 'accept: */*'   -H 'Content-Type: application/json'  -H 'Authorization: Bearer <api_token>'  -d '[
      {
        "name": "test",
        "ra": 0,
        "dec": 0,
        "photometry": [
          {
            "jd": 2461134.3933751667,
            "telescope": "TEST",
            "filter": "r",
            "magnitude": 20,
            "error": 0.1
          },
          {
            "jd": 2461133.3933751667,
            "telescope": "TEST",
            "filter": "r",
            "limit": 23.1
          }
        ]
      }
    ]'
    ```
    
    To upload a new photometry point to an existing target 

    ```
    curl -X 'POST'   'https://trove.as.arizona.edu/api/target/upload'   -H 'accept: */*'   -H 'Content-Type: application/json'  -H 'Authorization: Bearer <api_token>'  -d '[
      {
        "name": "test",
        "ra": 0,
        "dec": 0,
        "photometry": [
          {
            "jd": 2461135.3933751667,
            "telescope": "TEST",
            "filter": "g",
            "magnitude": 19.8,
            "error": 0.1
          }
        ]
      }
    ]'
    ```
    
    """
    try:
        targets = [_save_target(p) for p in payload]            
        return {"status": "success", "id": [t.id for t in targets]}

    except Exception as e:
        return {"status": "error", "message": str(e)}


### Shared helpers for the /{name}/... endpoints

class CommentSchema(Schema):
    comment: str

class CommentOutSchema(Schema):
    id: int
    user: str
    comment: str
    submit_date: datetime

def _get_target(request, name:str) -> Target:
    """
    Find the target this user can view with this name or alias (case-insensitive),
    raising a 404 if there isn't one. A target's own name takes priority over
    other targets' aliases. Private targets the user can't view are reported as
    not found, so the API doesn't reveal that they exist.
    """
    targets = list(targets_for_user(
        request.auth, Target.objects.filter(name__iexact=name), "view_target"
    ))
    if not targets:
        qs = Target.objects.filter(
            id__in=TargetName.objects.filter(name__iexact=name).values("target_id")
        )
        targets = list(targets_for_user(request.auth, qs, "view_target"))
    if not targets:
        raise HttpError(404, f"No target found with name or alias {name}")
    if len(targets) > 1:
        raise HttpError(400, f"{name} matches multiple targets: {sorted(t.name for t in targets)}")
    return targets[0]

@functools.cache
def _catalog_class_names():
    """Map catalog display names (e.g. "GLADE+") to the class names the catalog API uses"""
    catalogs = [UserGalaxy, AllWise] + GALAXY_CATALOGS + AGN_CATALOGS
    return {c().name: c.__name__ for c in catalogs}

def _standardize_associations(rows, target):
    """
    Put saved or freshly queried host galaxy / AGN rows into the same structure
    as the /api/catalog/ endpoints
    """
    catalog_names = _catalog_class_names()
    out = []
    for row in rows:
        # the saved rows use display column names, e.g. "RA" and "zErr"
        row = {HOST_DF_COLMAP_INVERSE.get(k, k): v for k, v in row.items()}
        row.pop("ang_dist", None)  # degrees, "offset" has it in arcsec
        # the saved rows combine asymmetric errors into a [neg, pos] list,
        # which are already in the *_neg_err and *_pos_err columns
        for col in ("z_err", "lumdist_err"):
            if isinstance(row.get(col), list):
                row[col] = None
        row["catalog"] = catalog_names.get(row.get("catalog"), row.get("catalog"))
        if row.get("offset") is None:
            row["offset"] = float(np.degrees(angular_separation(
                *np.radians([target.ra, target.dec, row["ra"], row["dec"]])
            )) * 3600)
        out.append(row)
    return out

def _saved_associations(target, key):
    te = TargetExtra.objects.filter(target=target, key=key).first()
    return _host_galaxy_rows(te.value) if te else []


### Endpoints

@router.get("/{name}/hosts")
def get_host_galaxies(request, name:str, saved:bool=True):
    """
    Endpoint to get the candidate host galaxies of a target, sorted by increasing
    probability of chance coincidence (Pcc)

    *Args*:
    - name (str): The name or alias of the target (case-insensitive)
    - saved (bool): If true (the default), return the host galaxies TROVE saved when it vetted the
                    target, which are the ones shown on the target page. If false, rerun the host
                    galaxy search (a 5 arcmin cone search with a Pcc < 0.15 cut on the galaxy catalogs);
                    the target's saved host galaxies are not changed.

    *Returns*:
    A list of dictionaries, one per candidate host, with the same columns as the
    /api/catalog/pcc_filter endpoint (e.g. "name", "ra", "dec", "z", "lumdist", "pcc",
    "offset" in arcsec, and "catalog"). Missing values are null. An empty list means no
    candidate hosts, or (with saved=true) that the target hasn't been vetted yet.

    *Example*:

    DON'T FORGET to change <api_token> to your API token, found on your TROVE user profile page!

    - The saved host galaxies
    ```
    curl -X 'GET' \\
    'https://trove.as.arizona.edu/api/target/AT2017gfo/hosts' \\
    -H 'accept: */*' \\
    -H 'Authorization: Bearer <api_token>'
    ```

    - Rerun the host galaxy search
    ```
    curl -X 'GET' \\
    'https://trove.as.arizona.edu/api/target/AT2017gfo/hosts?saved=false' \\
    -H 'accept: */*' \\
    -H 'Authorization: Bearer <api_token>'
    ```
    """
    target = _get_target(request, name)
    if saved:
        rows = _saved_associations(target, "Host Galaxies")
    else:
        rows = _to_records([host_association(
            target.id, galaxy_catalogs=[UserGalaxy] + GALAXY_CATALOGS, save=False
        )])
    rows = _standardize_associations(rows, target)
    return sorted(rows, key=lambda r: (r.get("pcc") is None, r.get("pcc")))

@router.get("/{name}/agn")
def get_associated_agn(request, name:str, saved:bool=True):
    """
    Endpoint to get the AGN associated with a target, nearest first

    *Args*:
    - name (str): The name or alias of the target (case-insensitive)
    - saved (bool): If true (the default), return the AGN TROVE saved when it vetted the target,
                    which are the ones shown on the target page. If false, rerun the AGN search
                    (a 2" cone search of the AGN catalogs, falling back to AllWISE mid-IR color
                    selection); the target's saved AGN are not changed.

    *Returns*:
    A list of dictionaries, one per AGN, with the same columns as the /api/catalog/cone_search
    endpoint (e.g. "name", "ra", "dec", "z", "lumdist", "offset" in arcsec, and "catalog").
    Missing values are null. An empty list means no associated AGN, or (with saved=true) that
    the target hasn't been vetted yet.

    *Example*:

    DON'T FORGET to change <api_token> to your API token, found on your TROVE user profile page!

    - The saved AGN
    ```
    curl -X 'GET' \\
    'https://trove.as.arizona.edu/api/target/AT2025xyz/agn' \\
    -H 'accept: */*' \\
    -H 'Authorization: Bearer <api_token>'
    ```

    - Rerun the AGN search
    ```
    curl -X 'GET' \\
    'https://trove.as.arizona.edu/api/target/AT2025xyz/agn?saved=false' \\
    -H 'accept: */*' \\
    -H 'Authorization: Bearer <api_token>'
    ```
    """
    target = _get_target(request, name)
    if saved:
        rows = _saved_associations(target, "Associated AGN")
    else:
        rows = _to_records([agn_association_2d(target.id, save=False)])
    rows = _standardize_associations(rows, target)
    return sorted(rows, key=lambda r: r["offset"])

@router.get("/{name}/photometry")
def get_photometry(request, name:str, filter:str|None=None, telescope:str|None=None,
                   min_mjd:float|None=None, max_mjd:float|None=None):
    """
    Endpoint to get the photometry of a target, oldest first. This is all of the photometry
    TROVE has, exactly as it is stored, with no cleaning or filtering of bad data.

    *Args*:
    - name (str): The name or alias of the target (case-insensitive)
    - filter (str): Only return photometry in these filters, as a comma-separated list
                    (ex. "g,r"). These must exactly match the stored filter names, which differ
                    between sources (ex. "g", "g-ZTF", "o").
    - telescope (str): Only return photometry from these telescopes, as a comma-separated list
                       (ex. "ZTF,ATLAS"). Matches any telescope name containing one of these,
                       ignoring case, so "ZTF" matches "ZTF DR24".
    - min_mjd (float): Only return photometry taken on or after this MJD
    - max_mjd (float): Only return photometry taken on or before this MJD

    *Returns*:
    A list of dictionaries in the same format the /api/target/upload endpoint accepts:
    "jd", "telescope", "filter", "magnitude", "error", and "limit". Detections have
    "magnitude" (and usually "error"); non-detections have "limit" (the upper limit
    magnitude) instead. Missing values are null.

    *Example*:

    DON'T FORGET to change <api_token> to your API token, found on your TROVE user profile page!

    - All photometry
    ```
    curl -X 'GET' \\
    'https://trove.as.arizona.edu/api/target/AT2025xyz/photometry' \\
    -H 'accept: */*' \\
    -H 'Authorization: Bearer <api_token>'
    ```

    - ZTF g and r photometry between two dates
    ```
    curl -X 'GET' \\
    'https://trove.as.arizona.edu/api/target/AT2025xyz/photometry?telescope=ZTF&filter=g,r&min_mjd=60990&max_mjd=61020' \\
    -H 'accept: */*' \\
    -H 'Authorization: Bearer <api_token>'
    ```
    """
    target = _get_target(request, name)
    qs = PhotometryReducedDatum.objects.filter(target=target).order_by("timestamp")

    if filter is not None:
        qs = qs.filter(bandpass__in=[f.strip() for f in filter.split(",")])
    if telescope is not None:
        q = Q()
        for tel in telescope.split(","):
            q |= Q(source_name__icontains=tel.strip()) | Q(telescope__icontains=tel.strip())
        qs = qs.filter(q)
    if min_mjd is not None:
        qs = qs.filter(timestamp__gte=Time(min_mjd, format="mjd").to_datetime(timezone=TimezoneInfo()))
    if max_mjd is not None:
        qs = qs.filter(timestamp__lte=Time(max_mjd, format="mjd").to_datetime(timezone=TimezoneInfo()))

    rows = list(qs.values_list(
        "timestamp", "source_name", "telescope", "bandpass", "brightness", "brightness_error", "limit"
    ))
    if not rows:
        return []
    jds = Time([r[0] for r in rows]).jd
    return [
        {
            "jd": float(jd),
            "telescope": source_name or tel or None,
            "filter": bandpass,
            "magnitude": mag,
            "error": err,
            "limit": limit,
        }
        for jd, (_, source_name, tel, bandpass, mag, err, limit) in zip(jds, rows)
    ]

@router.get("/{name}/lc_metrics")
def get_light_curve_metrics(request, name:str):
    """
    Endpoint to get the light curve metrics of a target. These are measured from the target's
    own estimated start time (t0), independent of any gravitational wave or other poorly
    localized event, and are the ones shown on the target page's photometry tab.

    *Args*:
    - name (str): The name or alias of the target (case-insensitive)

    *Returns*:
    null if the target has no detections. Otherwise a dictionary with keys
    (1) "t0", the estimated start time (MJD): the midpoint of the last non-detection and first
    detection, (2) "t0_is_fallback", true if there was no non-detection before the first
    detection, so t0 was instead set 1 day before it, (3) "lum", the peak luminosity (erg/s),
    null if the target has no distance, (4) "peak_time", the rise time from t0 to peak (days),
    and (5) "decay_rate", the decay rate after peak (mag/day). The last two are null if the
    light curve can't be fit.

    *Example*:

    DON'T FORGET to change <api_token> to your API token, found on your TROVE user profile page!

    ```
    curl -X 'GET' \\
    'https://trove.as.arizona.edu/api/target/AT2025xyz/lc_metrics' \\
    -H 'accept: */*' \\
    -H 'Authorization: Bearer <api_token>'
    ```
    """
    target = _get_target(request, name)
    return cached_basic_light_curve_metrics(target)

@router.get("/{name}/ps_score")
def get_point_source_score(request, name:str):
    """
    Endpoint to get the point source score of a target, and the details of any point
    source (star) it's associated with

    *Args*:
    - name (str): The name or alias of the target (case-insensitive)

    *Returns*:
    A dictionary with keys (1) "ps_score", which is 0 if the target is within 2" of a known star
    or variable star, 1 if it isn't, and null if the target hasn't been vetted yet, and
    (2) "matches", the stars within 2" of the target if ps_score is 0 (otherwise an empty list).
    Each match is a dictionary with "catalog", "name", and "offset" (in arcsec), nearest first.
    The matches are found by rerunning the point source search, so they reflect the catalogs
    as they are now.

    *Example*:

    DON'T FORGET to change <api_token> to your API token, found on your TROVE user profile page!

    ```
    curl -X 'GET' \\
    'https://trove.as.arizona.edu/api/target/AT2025xyz/ps_score' \\
    -H 'accept: */*' \\
    -H 'Authorization: Bearer <api_token>'
    ```
    """
    target = _get_target(request, name)
    te = TargetExtra.objects.filter(target=target, key="ps_score").first()
    ps_score = int(float(te.value)) if te else None

    matches = []
    if ps_score == 0:
        model_to_catalog = {c.catalog_model.__name__: c.__name__ for c in PS_CATALOGS}
        for model_name, (names, dists) in point_source_association(target.id).items():
            matches += [
                {"catalog": model_to_catalog.get(model_name, model_name), "name": str(n), "offset": d * 3600}
                for n, d in zip(names, dists)
            ]
    return {"ps_score": ps_score, "matches": sorted(matches, key=lambda m: m["offset"])}

@router.get("/{name}/mpc_match")
def get_mpc_match(request, name:str):
    """
    Endpoint to get the Minor Planet Center (MPC) match of a target, i.e. whether
    it's consistent with being a known asteroid

    *Args*:
    - name (str): The name or alias of the target (case-insensitive)

    *Returns*:
    null if TROVE hasn't checked the target against the MPC yet. Otherwise a dictionary with
    keys (1) "name", the name of the matching minor planet (null if there's no match),
    (2) "separation", its separation from the target, and (3) "date", the date of the
    detection that was checked. "separation" and "date" are null if there's no match.

    *Example*:

    DON'T FORGET to change <api_token> to your API token, found on your TROVE user profile page!

    ```
    curl -X 'GET' \\
    'https://trove.as.arizona.edu/api/target/AT2025xyz/mpc_match' \\
    -H 'accept: */*' \\
    -H 'Authorization: Bearer <api_token>'
    ```
    """
    target = _get_target(request, name)
    te = dict(TargetExtra.objects.filter(
        target=target, key__in=["mpc_match_name", "mpc_match_sep", "mpc_match_date"]
    ).values_list("key", "value"))
    if "mpc_match_name" not in te:
        return None

    def _clean(value):
        return None if value in (None, "", "None") else value

    match_name = _clean(te.get("mpc_match_name"))
    sep = _clean(te.get("mpc_match_sep")) if match_name else None
    match_date = _clean(te.get("mpc_match_date")) if match_name else None
    return {
        "name": match_name,
        "separation": float(sep.strip('[').strip(']')) if sep is not None else None,
        "date": match_date,
    }

def _comment_out(comment):
    return {
        "id": comment.id,
        "user": comment.user_name or (comment.user.get_username() if comment.user else ""),
        "comment": comment.comment,
        "submit_date": comment.submit_date,
    }

def _target_comments(target):
    return django_comments.get_model().objects.filter(
        content_type=ContentType.objects.get_for_model(Target),
        object_pk=str(target.id),
        site_id=settings.SITE_ID,
        is_public=True,
        is_removed=False,
    )

@router.get("/{name}/comments", response=List[CommentOutSchema])
def get_comments(request, name:str):
    """
    Endpoint to get all of the comments on a target, oldest first

    *Args*:
    - name (str): The name or alias of the target (case-insensitive)

    *Returns*:
    A list of dictionaries, one per comment, with keys "id", "user" (the username of the
    commenter), "comment", and "submit_date".

    *Example*:

    DON'T FORGET to change <api_token> to your API token, found on your TROVE user profile page!

    ```
    curl -X 'GET' \\
    'https://trove.as.arizona.edu/api/target/AT2025xyz/comments' \\
    -H 'accept: */*' \\
    -H 'Authorization: Bearer <api_token>'
    ```
    """
    target = _get_target(request, name)
    return [_comment_out(c) for c in _target_comments(target).select_related("user").order_by("submit_date")]

@router.post("/{name}/comments", response={201: CommentOutSchema})
def post_comment(request, name:str, payload:CommentSchema):
    """
    Endpoint to add a comment to a target. The comment is posted under your username.

    *Args*:
    - name (str): The name or alias of the target (case-insensitive)
    - payload: A JSON object with the key "comment", the text of the comment (max 3000 characters)

    *Returns*:
    The new comment, as a dictionary with keys "id", "user", "comment", and "submit_date".

    *Example*:

    DON'T FORGET to change <api_token> to your API token, found on your TROVE user profile page!

    ```
    curl -X 'POST' \\
    'https://trove.as.arizona.edu/api/target/AT2025xyz/comments' \\
    -H 'accept: */*' \\
    -H 'Content-Type: application/json' \\
    -H 'Authorization: Bearer <api_token>' \\
    -d '{"comment": "Spectrum shows broad H-alpha, likely a SN II"}'
    ```
    """
    target = _get_target(request, name)
    text = payload.comment.strip()
    if not text:
        raise HttpError(400, "The comment can't be empty")
    if len(text) > COMMENT_MAX_LENGTH:
        raise HttpError(400, f"The comment can't be longer than {COMMENT_MAX_LENGTH} characters")

    user = request.auth
    comment = django_comments.get_model().objects.create(
        content_type=ContentType.objects.get_for_model(Target),
        object_pk=str(target.id),
        site_id=settings.SITE_ID,
        user=user,
        user_name=user.get_username(),
        user_email=user.email,
        comment=text,
        submit_date=timezone.now(),
        ip_address=request.META.get("REMOTE_ADDR"),
    )
    comment_was_posted.send(sender=comment.__class__, comment=comment, request=request)
    return 201, _comment_out(comment)
