import base64
import io
import logging
import math
import os
from django import template
from django.conf import settings
from django.core.cache import cache
from django.template.defaultfilters import stringfilter
from tom_dataproducts.models import ReducedDatum, PhotometryReducedDatum
from astropy.coordinates import SkyCoord
from astropy.time import Time
from matplotlib.figure import Figure
import babamul
import json
import re

logger = logging.getLogger(__name__)

register = template.Library()

TNS_PREFIXES = ["AT", "SN", "TDE", "FRB"]
ZTF_FILTERS = {1: "g", 2: "r", 3: "i"}


@register.filter
def ecliptic_lng(target):
    sc = SkyCoord(target.ra, target.dec, unit='deg')
    return sc.barycentrictrueecliptic.lon.deg


@register.filter
def ecliptic_lat(target):
    sc = SkyCoord(target.ra, target.dec, unit='deg')
    return sc.barycentrictrueecliptic.lat.deg

@register.simple_tag
def count_phot(target):
    return PhotometryReducedDatum.objects.filter(
        target_id=target.id
    ).count()

@register.simple_tag
def count_spec(target):
    return ReducedDatum.objects.filter(
        data_type="spectroscopy",
        target_id=target.id
    ).count()

@register.filter
def isnan(flt):
    return math.isnan(flt)

@register.filter
@stringfilter
def split_name(name):
    """Splits the name into a prefix, consisting of no digits, and a basename, which starts with its first digit"""
    res = re.match(r'(?P<prefix>\D*)(?P<basename>.*)', name)
    name_info = res.groupdict()
    if name_info['prefix'] == 'FRB':
        name_info['tns_objname'] = name
    elif name_info['prefix'] in TNS_PREFIXES:
        name_info['tns_objname'] = name_info['basename']
    else:
        name_info['tns_objname'] = None
    return name_info

@register.inclusion_tag('tom_targets/partials/aladin_custom.html')
def aladin_custom(target):
    """
    Displays Aladin skyview of the given target along with basic finder chart annotations and circles around potential
    host galaxies. The resulting image is downloadable. This templatetag only works for sidereal targets.
    """
    target_extra = target.targetextra_set.filter(key='Host Galaxies')
    if target_extra.exists():
        galaxies = json.loads(target_extra.first().value)
    else:
        galaxies = []
    return {'target': target, 'galaxy_ras': [g['RA'] for g in galaxies], 'galaxy_decs': [g['Dec'] for g in galaxies]}

@register.simple_tag
def babamul_cutouts(target):
    """
    Returns the latest LSST and ZTF alert cutout triplets within 2" of the target from Babamul, as
    {survey: {"png": base64 PNG, "meta": {label: value}}}. Surveys with no alerts are omitted, so an empty
    dict means there is nothing to show. Results are cached for 24 hours unless a query failed.
    """
    if target.type != "SIDEREAL":
        return {}
    cache_key = f"babamul_cutouts_{target.id}"
    cutouts = cache.get(cache_key)
    if cutouts is None:
        cutouts, ok = _fetch_babamul_cutouts(target)
        if ok:
            cache.set(cache_key, cutouts, 24 * 60 * 60)
    return cutouts

def _fetch_babamul_cutouts(target):
    babamul_api_token_key = "BABAMUL_API_TOKEN"
    if not os.environ.get(babamul_api_token_key):
        os.environ[babamul_api_token_key] = settings.BABAMUL_API_TOKEN

    cutouts = {}
    ok = True
    for survey in ["LSST", "ZTF"]:
        try:
            alertlist = babamul.api.get_alerts(survey, ra=target.ra, dec=target.dec, radius_arcsec=2)
            if not alertlist:
                continue
            latest = sorted(alertlist, key=lambda a: a.candidate.jd, reverse=True)[0]

            fig = Figure(figsize=(12, 4))
            latest.plot_cutouts(axes=list(fig.subplots(1, 3)), show=False)
            buf = io.BytesIO()
            fig.savefig(buf, format="png", bbox_inches="tight")

            cand = latest.candidate
            band = ZTF_FILTERS.get(cand.fid) if survey == "ZTF" else getattr(cand.band, "value", cand.band)
            obstime = Time(cand.jd, format="jd")
            offset = SkyCoord(target.ra, target.dec, unit="deg").separation(SkyCoord(cand.ra, cand.dec, unit="deg"))
            cutouts[survey] = {
                "png": base64.b64encode(buf.getvalue()).decode(),
                "meta": {
                    "Survey": survey,
                    "Object ID": latest.objectId,
                    "Candidate ID": latest.candid,
                    "Observed (UTC)": obstime.iso[:19],
                    "Observed (MJD)": f"{obstime.mjd:.5f}",
                    "Band": band,
                    "Magnitude": f"{cand.magpsf:.2f} ± {cand.sigmapsf:.2f}",
                    "Reliability": "—" if latest.drb is None else f"{latest.drb:.2f}",
                    "Alert RA, Dec": f"{cand.ra:.6f}, {cand.dec:.6f}",
                    "Offset from target": f'{offset.arcsec:.2f}"',
                },
            }
        except Exception:
            logger.exception(f"Failed to get {survey} cutouts from Babamul for {target.name}")
            ok = False
    return cutouts, ok
