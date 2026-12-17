"""
Some general functions useful for vetting photometry
"""

import hashlib
import logging
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional, Tuple

import numpy as np
import pandas as pd
from astropy import units as u
from astropy.stats import akaike_info_criterion_lsq as info_crit
from astropy.time import Time
from candidate_vetting.public_catalogs.phot_catalogs import TNS_Phot
from django.conf import settings
from django.core.cache import cache
from django.db.models import Count, Max
from scipy.optimize import curve_fit
from tom_antares.antares import AntaresDataService
from tom_dataproducts.models import PhotometryReducedDatum
from tom_targets.models import TargetExtra
from tom_nonlocalizedevents.models import EventSequence, NonLocalizedEvent

from trove_targets.templatetags.photometry_extras import error_to_snr
from trove_targets.models import Target

from .tasks import async_atlas_query

logger = logging.getLogger(__name__)

FILTER_PRIORITY_ORDER = [
    "r", "g", "o", "c", "w", "V", "R", "G", "i", "I", "B"
]

# common optical filters + ATLAS o,c + other misc optical survey filters
OPTICAL_FILTS = [
    # SDSS ugrizy
    "g",
    "r",
    "i",

    # Johnson-Cousins
    "B",
    "V",
    "R",
    "I",

    # ATLAS
    "o",
    "c",

    # other, misc
    "G", # GAIA G
    "w", # Pan-STARRS wide
]

PHOT_SCORE_MIN = 0.1

# light curve metrics for targets without a GW event, measured from the
# target's own t0 (see `estimate_t0`) rather than an EM model's window
BASIC_LC_T_PRE = 0  # days since t0
BASIC_LC_T_POST = 200  # days since t0
BASIC_LC_SNR_MIN = 3
BASIC_LC_MIN_TIME_SEPARATION = 0.0417  # days, same as the KN model
# t0 is set this many days before the first detection when there is no earlier
# non-detection, so the first detection is still inside the fit (dt > 0)
T0_FALLBACK_DAYS = 1
PREDETECTION_SNR_THRESHOLD = (
    5  # require a S/N of 5 for a predetection to be considered real
)
FORCEDPHOT_SNR_THRESHOLD = (
    5 # require a S/N of 5 for ATLAS/ZTF FP to be considered real
)

FILTER_EFF_FREQ = {
    'u': 8.468e14 * u.Hz,
    'g': 6.289e14 * u.Hz,
    'r': 4.832e14 * u.Hz,
    'i': 3.948e14 * u.Hz,
    'z': 3.343e14 * u.Hz,
    'y': 3.043e14 * u.Hz,
    'U': 8.468e14 * u.Hz,
    'B': 6.810e14 * u.Hz,
    'V': 5.483e14 * u.Hz,
    'R': 4.610e14 * u.Hz,
    'I': 3.807e14 * u.Hz,
    'c': 5.4e14 * u.Hz, # ATLAS cyan
    'o': 4.8e14 * u.Hz, # ATLAS orange
    'G': 5.5e14 * u.Hz, # Gaia G-band
    'w': 5.208e14 * u.Hz, # Pan-STARRS w (wide)
    'F070W': 4.310e14 * u.Hz, # JWST
    'F090W': 3.362e14 * u.Hz,
    'F115W': 2.629e14 * u.Hz,
    'F150W': 2.019e14 * u.Hz,
    'F182M': 1.631e14 * u.Hz,
    'F200W': 1.526e14 * u.Hz,
    'F250M': 1.199e14 * u.Hz,
    'F277W': 1.101e14 * u.Hz,
    'F300M': 1.006e14 * u.Hz,
    'F335M': 0.894e14 * u.Hz,
    'F356W': 0.850e14 * u.Hz,
    'F360M': 0.829e14 * u.Hz,
    'F444W': 0.690e14 * u.Hz,
    'F560W': 0.537e14 * u.Hz,
    'F770W': 0.399e14 * u.Hz,
    'F1000W': 0.303e14 * u.Hz,
    'F1130W': 0.265e14 * u.Hz,
    'F1280W': 0.236e14 * u.Hz,
    'F1500W': 0.201e14 * u.Hz,
    'F1800W': 0.168e14 * u.Hz,
    'F2100W': 0.146e14 * u.Hz,
    'F2550W': 0.119e14 * u.Hz,
    'F062': 4.962e14 * u.Hz, # Roman
    'F087': 3.494e14 * u.Hz,
    'F106': 2.876e14 * u.Hz,
    'F129': 2.355e14 * u.Hz,
    'F146': 2.355e14 * u.Hz,
    'F158': 1.929e14 * u.Hz,
    'F213': 1.421e14 * u.Hz,
}


def _powerlaw(x, a, y0):
    """
    Powerlaw that returns a logarithmic y value
    """
    return y0 - a * np.log10(x)


def _log10_sum_powers(x, a1, a2, x0):
    """Stable log10((x/x0)**-a1 + (x/x0)**-a2).

    Evaluated via logaddexp so large exponents or extreme x/x0 (which the
    optimizer can step into) don't overflow to inf / underflow to log10(0).
    """
    lnu = np.log(x / x0)
    return np.logaddexp(-a1 * lnu, -a2 * lnu) / np.log(10)


def _broken_powerlaw_concave_down(x, a1, a2, y0, x0):
    """Smoothly broken powerlaw, CONCAVE DOWN branch. Original TROVE model.

    With u = x/x0 the two components are combined additively in flux,

        mag = y0 - log10(u**-a1 + u**-a2)

    `log10(sum of powers of u)` is concave up in log10(u), so negating it
    makes this CONCAVE DOWN in the (log10 t, mag) plane.
    """
    return y0 - _log10_sum_powers(x, a1, a2, x0)


def _broken_powerlaw_concave_up(x, a1, a2, y0, x0):
    """Smoothly broken powerlaw, CONCAVE UP branch. The complement of the above.

        mag = y0 + log10(u**-a1 + u**-a2)
    """
    return y0 + _log10_sum_powers(x, a1, a2, x0)


def _ordered(base):
    """Reparameterise `base(x, a1, a2, ...)` as `(x, a1, delta, ...)`, a2 = a1 + delta.

    Both broken powerlaws are symmetric under swapping a1 and a2, which gives
    the fit two identical minima and makes convergence and interpretation
    unstable. Requiring `delta >= 0` breaks that symmetry with a box bound,
    and pins a1 as the LATE-time index for both branches, so one expression
    reads the decay rate off either.

    This replaces the original device for breaking the same symmetry -- bounding
    a1 < 0 < a2 -- which also, unintentionally, restricted the model to one of
    the six break shapes.
    """

    def wrapped(x, a1, delta, y0, x0):
        return base(x, a1, a1 + delta, y0, x0)

    return wrapped


def _ssr(model_y, data_y):
    """Sum of the squares of the residuals"""
    residuals = data_y - model_y
    return np.sum(residuals**2)


def _flux_to_lum(flux, lumdist):
    """convert flux to lum. Everything should be astropy quantities"""
    return 4 * np.pi * lumdist**2 * flux

def _mean_decline(popt, mag_slope_per_dex, t_data, window=None):
    """
    Mean decline rate (mag/day, positive = fading) from the late-time
    slope d(mag)/d(log10 t), averaged from peak to a later time.

    popt              : (a1, a2, peak_mag, peak_time) from the fit
    mag_slope_per_dex : late-time d(mag)/d(log10 t) of the selected model,
                        positive = fading
    t_data            : times of the fitted data (days), used for the valid range
    window            : days after peak to average over; None = to the last data point
    """
    # robustly unpack popt with different models
    t_pk = 0
    if len(popt)>2:
        t_pk = popt[-1]

    # compute a starting time for the window
    t_start = max(t_pk, np.nanmin(t_data[t_data > 0]))
    
    # find t_end for comparing to t_pk
    t_hi = np.nanmax(np.asarray(t_data, float))
    t_end = t_hi if window is None else min(t_pk + window, t_hi)
    if t_end <= t_pk:
        raise ValueError("Peak is at the end of the data; no decline to measure.")

    return mag_slope_per_dex * np.log10(t_end / t_start) / (t_end - t_start)

def load_phot_df(target_id: int) -> pd.DataFrame:
    """
    Get the photometry for this target_id and parse into a dataframe for further
    analysis. Has no `dt` column, since that depends on which time it is measured from
    """
    target = Target.objects.filter(id=target_id)[0]

    # get the photometry
    phot = list(PhotometryReducedDatum.objects.filter(target=target))

    # clean up the photometry
    fordf = dict(
        telescope=[],
        mjd=[],
        mag=[],
        magerr=[],
        upperlimit=[],
        filter=[],
    )

    if len(phot) == 0:
        # just return an empty dataframe
        return pd.DataFrame(fordf)

    for p in phot:
        if hasattr(p, "source_name"):
            fordf["telescope"].append(p.source_name)
        elif p.telescope:
            fordf["telescope"].append(p.telescope)
        else:
            fordf["telescope"].append("unknown")

        if not hasattr(p, "timestamp"):
            continue
        fordf["mjd"].append(Time(p.timestamp).mjd)

        if not p.bandpass:
            continue
        fordf["filter"].append(p.bandpass)

        if p.brightness is not None:
            fordf["mag"].append(p.brightness)
            fordf["upperlimit"].append(False)
            if p.brightness_error is not None:
                fordf["magerr"].append(p.brightness_error)
            else:
                fordf["magerr"].append(0)
        elif p.limit is not None:
            fordf["upperlimit"].append(True)
            fordf["mag"].append(p.limit)
            fordf["magerr"].append(np.nan)
        else:
            continue

    fordf["filter"] = standardize_filter_names(fordf["filter"])

    photdf = pd.DataFrame(fordf)

    # clean out the 0's in the magerr column because it breaks the fitting
    # 2.5 / (3 * log(10)) is the constant 3 sigma uncertainty so let's assume this
    # as a worst case scenario
    photdf["magerr"] = photdf.magerr.replace(0, 2.5 / (3 * np.log(10)))

    # add a SNR column to the dataframe
    photdf["snr"] = error_to_snr(photdf.magerr)

    return photdf


def _get_phot(target_id: int, nonlocalized_event: NonLocalizedEvent) -> pd.DataFrame:
    """
    The photometry for this target_id, with a `dt` column of days since the
    nonlocalized event
    """
    photdf = load_phot_df(target_id)
    if not len(photdf):
        return photdf

    # get the GW event discovery date
    gw_disc_date = Time(
        EventSequence.objects.filter(nonlocalizedevent_id=nonlocalized_event.id)
        .last()
        .details["time"]
    ).mjd

    # add a dt column to the dataframe
    photdf["dt"] = photdf.mjd - gw_disc_date
    return photdf


def drop_unreliable_forced_phot(photdf: pd.DataFrame) -> pd.DataFrame:
    """
    Drop ATLAS / ZTF forced photometry below FORCEDPHOT_SNR_THRESHOLD (which
    includes all of their non-detections, since those have no SNR)
    """
    return photdf[~(
        (
            (photdf.snr < FORCEDPHOT_SNR_THRESHOLD) | np.isnan(photdf.snr)
        ) & (
            (photdf.telescope == "ATLAS") |
            (photdf.telescope == "ATLAS FP") |
            (photdf.telescope == "ZTF FP")
        )
    )
    ]


def estimate_t0(photdf: pd.DataFrame, snr_min: float) -> Tuple[Optional[float], bool]:
    """
    Estimate when a transient began, for a target without a GW event to time it from.

    The first detection is the earliest non-upper-limit with SNR >= snr_min after
    dropping unreliable forced photometry. t0 is the midpoint between it and the
    last non-detection before it (an upper limit or a point below snr_min, forced
    photometry included). With no earlier non-detection, t0 falls back to
    T0_FALLBACK_DAYS before the first detection.

    RETURNS
    -------
    t0: float or None
        The MJD of t0, None if there are no detections
    is_fallback: bool
        True when there was no earlier non-detection to constrain t0
    """
    if not len(photdf):
        return None, False

    dets = drop_unreliable_forced_phot(photdf)
    dets = dets[~dets.upperlimit & (dets.snr >= snr_min)]
    if not len(dets):
        return None, False
    first_det = dets.mjd.min()

    nondets = photdf[
        (photdf.mjd < first_det) & (photdf.upperlimit | (photdf.snr < snr_min))
    ]
    if len(nondets):
        return (nondets.mjd.max() + first_det) / 2, False
    return first_det - T0_FALLBACK_DAYS, True


def _get_post_disc_phot(
    target_id: int,
    nonlocalized_event: NonLocalizedEvent,
    t_post: float = np.inf,
    t_pre: float = 0,
) -> pd.DataFrame:
    photdf = _get_phot(target_id, nonlocalized_event)
    if not len(photdf):
        return
    phot_post_disc = photdf.loc[(t_post >= photdf.dt) & (photdf.dt >= t_pre)]
    return phot_post_disc


def _get_pre_disc_phot(
    target_id: int,
    nonlocalized_event: NonLocalizedEvent,
    t_pre: float = 0,
) -> pd.DataFrame:
    photdf = _get_phot(target_id, nonlocalized_event)
    if not len(photdf):
        return
    phot_pre_disc = photdf[photdf.dt < t_pre]
    return phot_pre_disc


def _get_window_stats(min_idx, max_idx, isdet):
    return int(sum(isdet[min_idx:max_idx])), int(len(isdet[min_idx:max_idx]))


def standardize_filter_names(
    filters: list[str], delimiters: list[str] = [".", "-", " "]
) -> list[str]:

    newfilters = []
    for filt in filters:
        newfilt = filt
        for delim in delimiters:
            newfilt = newfilt.split(delim)[0]
        newfilters.append(newfilt.strip())
    return newfilters


def estimate_max_find_decay_rate(
    dt_days: Iterable[float],
    mag: Iterable[float],
    magerr: Iterable[float],
    t_pre: Iterable[float],
    t_post: Iterable[float],
    min_time_separation: Optional[float] = None,
) -> Tuple[float, float, float]:
    """
    Fit both a single and broken powerlaw to the data, compute AIC, and
    takes the "better" fit (lower AIC) and uses that to find an analytic time
    of maximum and decay rate over peak_time -> t_post

    PARAMETERS
    ---------
    dt_days: Iterable[float]
        A list/array of the days since the GW discovery.
    mag: Iterable[float]
        A list/array of the magnitudes since the GW discovery
    magerr: Iterable[float]
        A list/array of the magnitude errors since the GW discovery
    t_pre, t_post: Iterable[float]
        Start and end times for the window in which we fit photometry
    min_time_separation: float, optional
        Refuse the fit if `max(dt) - min(dt)` (over the de-duplicated points
        used for fitting) is below this many days.

    RETURNS
    -------
    max_time: float
        Days since GW discovery for max to occur
    decay_rate: float
        The late-time logarithmic slope of the light curve, in d(mag)/d(log(10))
    """

    # define some useful variables
    pl_nparams = 2  # the degrees of freedom in a powerlaw model (m, y0, x0)
    bpl_nparams = (
        4  # the degrees of freedom in a broken powerlaw model (y0, x0, s, m1, m2)
    )

    dt_days = np.asarray(dt_days, dtype=float)
    mag = np.asarray(mag, dtype=float)
    magerr = np.asarray(magerr, dtype=float)

    _in_domain = (
        (dt_days > t_pre)
        & (dt_days <= t_post)
        & np.isfinite(mag)
        & np.isfinite(magerr)
        & (magerr > 0)
    )
    n_dropped_domain = int((~_in_domain).sum())
    if n_dropped_domain:
        logger.info(
            "Dropped %d photometry row(s) with non-finite mag/magerr, "+
            f"magerr <= 0, or dt outside of [{t_pre}, {t_post}] days time "+
            "window, before fitting",
            n_dropped_domain,
        )
    # models are in log(t), so fit in time since t_pre (> 0 by the filter above)
    dt_days_tofit = dt_days[_in_domain] - t_pre
    mag_tofit = mag[_in_domain]
    magerr_tofit = magerr[_in_domain]

    # Drop rows that repeat a measurement already present
    if dt_days_tofit.size:
        _, _keep = np.unique(
            np.column_stack((dt_days_tofit, mag_tofit)), axis=0, return_index=True
        )
        _keep.sort()
        if _keep.size < dt_days_tofit.size:
            logger.info(
                "Dropped %d duplicated photometry row(s) before fitting",
                dt_days_tofit.size - _keep.size,
            )
        dt_days_tofit = dt_days_tofit[_keep]
        mag_tofit = mag_tofit[_keep]
        magerr_tofit = magerr_tofit[_keep]

    n_epochs = int(np.unique(dt_days_tofit).size)
    if n_epochs < 2:
        raise RuntimeError(
            f"Only {n_epochs} distinct epoch(s) within "+
            f"[{t_pre}, {t_post}] days; "+
            "decay rate is not determined by this data"
        )

    if min_time_separation is not None:
        time_separation_days = float(dt_days_tofit.max() - dt_days_tofit.min())
        if time_separation_days < min_time_separation:
            raise RuntimeError(
                f"Baseline {time_separation_days:.3f} days < min_time_separation ="
                f"{min_time_separation:.3f} days; refusing to fit"
            )

    curve_fit_kwargs = dict(
        xdata=dt_days_tofit,
        ydata=mag_tofit,
        sigma = magerr_tofit,
        absolute_sigma=True,
        maxfev=5_000,
        ftol=1e-8,
    )

    try:
        pl_popt, pl_pcov = curve_fit(_powerlaw, **curve_fit_kwargs)
    except (RuntimeError, ValueError):
        # RuntimeError if it doesn't converge; ValueError if the model
        # produced a non-finite residual (belt-and-suspenders -- the dt > 0
        # filter above should already rule this out for these two models)
        pl_popt, _pl_pcov = None, None

    broken_fits = {}
    if n_epochs > bpl_nparams + 2:
        # a1 free over the whole line -- the sign is no longer used to break
        # the a1 <-> a2 swap symmetry, `delta >= 0` does that instead.
        bpl_bounds = [
            (-np.inf, np.inf),  # a1: the LATE-time index (see `_ordered`)
            (0, np.inf),        # delta = a2 - a1, >= 0 to order the two
            (
                0,
                2 * mag_tofit.max(),
            ),  # y0 bound, really shouldn't be outside this range
            (
                # x0 == 0 would divide by zero in (x/x0)**exponent; a tiny
                # positive floor keeps the optimizer away from that boundary
                # without meaningfully narrowing the search (it's far below
                # any real observing cadence).
                1e-6,
                dt_days_tofit.max(),
            ),  # x0 bound, really shouldn't be greater than max(dt)
        ]
        for label, base in (
            ("broken_concave_down", _broken_powerlaw_concave_down),
            ("broken_concave_up", _broken_powerlaw_concave_up),
        ):
            try:
                popt, _ = curve_fit(
                    _ordered(base), bounds=list(zip(*bpl_bounds)), **curve_fit_kwargs
                )
            except (RuntimeError, TypeError, ValueError) as exc:
                logger.warning(f"Failed on the {label} fit with {exc}")
                continue
            a1, delta, y0, x0 = popt
            # store in the model's own (a1, a2, y0, x0) signature
            broken_fits[label] = (base, np.array([a1, a1 + delta, y0, x0]))

    # ---- choose between them on the AIC -------------------------------
    # `mag_slope_per_dex` is d(mag)/d(log10 t) at late times: POSITIVE means
    # the magnitude is rising, i.e. the source is getting FAINTER.
    options = []
    if pl_popt is not None:
        # mag = y0 - a*log10(t)  =>  slope = -a, at all times
        options.append(
            ("powerlaw", _powerlaw, pl_popt, pl_nparams, -pl_popt[0])
        )

    for label, (base, popt) in broken_fits.items():
        # with a1 <= a2 the late-time asymptote is governed by a1:
        #   concave down  mag -> y0 + a1*log10(t)   =>  slope = +a1
        #   concave up    mag -> y0 - a1*log10(t)   =>  slope = -a1
        slope = popt[0] if base is _broken_powerlaw_concave_down else -popt[0]
        options.append((label, base, popt, bpl_nparams, slope))

    if not options:
        raise RuntimeError(
            "Both a powerlaw and broken powerlaw failed to fit the data!"
        )

    if len(options) == 1:
        # nothing to compare against; AIC is undefined for n <= n_params + 1
        # and was not computed in this case before either
        label, model, best_fit_params, _nparams, mag_slope_per_dex = options[0]
    else:
        scored = []
        for label, f, popt, k, slope in options:
            ssr = _ssr(f(dt_days_tofit, *popt), mag_tofit)
            scored.append(
                (info_crit(ssr, k, len(mag_tofit)), label, f, popt, slope)
            )
        scored.sort(key=lambda row: row[0])
        _aic, label, model, best_fit_params, mag_slope_per_dex = scored[0]
        logger.info(
            "Model selected: %s (AIC %s)",
            label,
            ", ".join(f"{lb}={ac:.2f}" for ac, lb, *_ in scored),
        )

    # finally, compute the maximum time using a finely spaced array
    # from min -> max of the dt_days array
    xtest = np.linspace(
        np.min(dt_days_tofit), np.max(dt_days_tofit), 100 * t_post
    )
    ytest = model(xtest, *best_fit_params)
    max_time = xtest[
        np.argmin(ytest)
    ] + t_pre  # need to use min here b/s magnitudes are backwards; shift back to dt frame

    # convert the power law index to mag/day
    decay_rate = _mean_decline(best_fit_params, mag_slope_per_dex, xtest)

    # the fit was done in dt - t_pre; return a model that takes dt directly
    def model_dt(x, *p, _m=model):
        return _m(np.asarray(x, dtype=float) - t_pre, *p)

    return model_dt, best_fit_params, max_time, decay_rate


def _mag_to_flux(mag, magerr=None):
    """
    Convert AB magnitude to flux in W/m^2/Hz.

    For AB magnitudes: flux (Jy) = 10^((8.9 - mag) / 2.5)
    1 Jy = 1e-26 W/m^2/Hz
    """
    flux_jy = 10**((8.9 - mag) / 2.5)
    flux = flux_jy * 1e-26

    if magerr is not None:
        dflux = np.abs(flux * magerr * np.log(10) / 2.5)
        return flux, dflux
    return flux


def compute_peak_lum(
    mag: Iterable[float],
    magerr: Iterable[float],
    filters: Iterable[str],
    lumdist: u.Quantity,
    consider_err: bool = True,
) -> float:
    """
    Computes the peak luminosity (nu L_nu) for comparison with models

    Parameters
    ----------
    mag: Iterable[float]
        An array of magnitudes
    magerr: Iterable[float]
        An array of magnitude errors
    filters: Iterable[str]
        The telescope filters used for conversion to optical luminosity
    lumdist: float
        The luminosity distance to calculate the luminosity at as an astropy Quantity
    consider_err: bool
        It is possible that the peak magnitude has large uncertainties. To be
        conservative we can consider the 3-sigma uncertainty on the peak magnitude as
        the peak value to compute the luminosity for. Default is True (to be the most
        conservative with our cuts!)

    Returns
    -------
    The peak luminosity (nu L_nu) in erg/s
    """
    mag = np.asarray(mag, dtype=float)
    magerr = np.asarray(magerr, dtype=float)
    filters = np.asarray(filters)

    _valid = np.isfinite(mag) & np.isfinite(magerr)
    mag, magerr, filters = mag[_valid], magerr[_valid], filters[_valid]

    if len(mag) == 0:
        return None

    flux, dflux = _mag_to_flux(mag, magerr)

    fluxmax_idx = np.argmax(flux)
    fluxmax = flux[fluxmax_idx]
    if consider_err:
        fluxmax += 3 * dflux[fluxmax_idx]
    filtermax = filters[fluxmax_idx]

    fluxmax = fluxmax * u.Unit("W/m^2/Hz")
    lummax = _flux_to_lum(fluxmax, lumdist).to("erg/s/Hz")

    freq_eff = FILTER_EFF_FREQ.get(filtermax, 5.0e14 * u.Hz)
    nu_lummax = (freq_eff * lummax).to("erg/s").value
    return nu_lummax


def get_predetection_stats(
    mjd: list[float], magerr: list[float], det_snr_thresh: int = 5, window_size: int = 5
) -> tuple[list[int], list[int]]:
    """
    Uses a sliding window to find all predetections within window_size and
    returns 1) a list of the number of predetections and 2) a list of the number
    of observations within that window

    Parameters
    ----------
    mjd: list[float]
        A list of the MJDs of the observations
    magerr: list[bool]
        A list the same length as mjd with the uncertainty on the magnitude. We use
        this with `det_snr_thresh` to determine if the observation is a detection
    det_thresh: int
        The required signal to noise ratio for a point to be considered a detection
    window_size: int
        The window size in days. Default is 5.

    Returns
    -------
    Two lists: 1) the number of predetections in each window and 2) the number of
    observations in each window
    """

    # derive an array of if the observation is a detection
    isdet = ~np.isnan(magerr) * (magerr < 2.5 / (det_snr_thresh * np.log(10)))

    # sort both arrays according to the MJD
    sorted_idx = np.argsort(mjd)
    times = mjd[sorted_idx]
    isdet = isdet[sorted_idx]

    # now iterate from 0+window_size to end-window_size
    res = [
        _get_window_stats(
            np.where(times == times[i - window_size])[0][0],
            np.where(times == times[i + window_size])[0][0],
            isdet,
        )
        for i in range(0 + window_size, len(isdet) - window_size, 1)
    ]

    # now we can transpose the result and return
    return tuple(zip(*res))


def find_public_phot(
        target: Target, forced_phot_tol=1, days_ago_max=200, queue_priority=100,
        query_atlas_fp=True, query_tns_phot=True, query_antares_phot=True
) -> None:
    """Query TNS, ATLAS Forced photometry, and other services for publicly available
    photometry. After querying for new photometry it will automatically add it to
    the target.

    Parameters
    ----------
    target: Target
        The Trove Target model object to find data for
    forced_phot_tol: int = 1
        The tolerance in days on ATLAS forced photometry. If we have queried for forced
        photometry in the past forced_phot_tol days, we skip querying for more.
    days_ago_max: int = 200
        The days ago to query the ATLAS forced photometry server for. If forced
        photometry already exists from ATLAS within days_ago_max, we only query for the
        days since the last existing photometry point.

    Returns
    -------
    A boolean, True if new TNS photometry was created, False if no new photometry was
    found
    """

    # check TNS for any new photometry
    created_new_tns_phot = False
    if query_tns_phot:
        created_new_tns_phot, tns_reply = TNS_Phot("tns").query(target, timelimit=10)

    # check ANTARES for new ZTF and LSST photometry from alerts
    if query_antares_phot:
        logger.info("Checking ANTARES for new photometry")
        try:
            data_service = AntaresDataService()
            data = data_service.query_reduced_data(target)
            data_service.to_reduced_datums(target, data)
        except Exception as exc:
            logger.error(exc)
            
    # in some cases, we won't want to query ATLAS FP because it isn't constraining
    # for dim transients in LSST alerts
    if not query_atlas_fp:
        logger.info("Skipping ATLAS FP query, as requested")
        return created_new_tns_phot

    # apply same logic as above for **any** transient for which the latest >5-sigma
    # detection is too dim for ATLAS FP to be constraining
    fp_sig_dets = target.photometryreduceddatum_set.filter(
        brightness_error__lte=2.5/np.log(10)/FORCEDPHOT_SNR_THRESHOLD
    )
    if fp_sig_dets.exists():
        latest_det = fp_sig_dets.latest()
        if latest_det.brightness > settings.ATLAS_FORCEDPHOT_LIMITINGMAG:
            logger.info("Skipping ATLAS FP query as latest >5sigma detection "
                        f"{latest_det.brightness:.2f} ± {latest_det.brightness_error:.2f} "
                        "suggests ATLAS FP will not be constraining")
            return created_new_tns_phot

    # query ATLAS for new forced photometry
    # get the most recent ATLAS forced photometry point
    atlas_data = target.photometryreduceddatum_set.filter(
        source_name__in=["ATLAS", "ATLAS FP"]
    )
    query_atlas = True
    days_ago = (
        days_ago_max  # initialize days_ago as the maximum, and recompute as needed
    )
    if atlas_data.count():  # if this is true there is existing ATLAS data
        last_atlas_point = atlas_data.order_by("timestamp").last()
        now = datetime.now(tz=timezone.utc)
        # then we should only query ATLAS for this target for forced photometry
        # since the last point we have, if at all
        days_ago = (now - last_atlas_point.timestamp).days
        if last_atlas_point.timestamp < now - timedelta(days=forced_phot_tol):
            query_atlas = (
                days_ago > 3
            )  # otherwise ATLAS probably won't have anything new
            if query_atlas:
                logger.info(
                    f"ATLAS photometry already exists for {target.name}, but most "
                    f"recent {days_ago} days > forced_phot_tol = {forced_phot_tol} "
                    "days ago --> querying again"
                )
            else:
                logger.info(
                    f"ATLAS photometry already exists for {target.name}, but most "
                    f"recent {days_ago} days < 3 "
                    "days ago --> NOT querying again"
                )
        else:
            # then we have already queried ATLAS for this target in the past forced_phot_tol days
            logger.info(
                f"ATLAS photometry already exists for {target.name}, but most "
                f"recent {days_ago} days < forced_phot_tol = {forced_phot_tol} "
                "days ago --> NOT querying again"
            )
            query_atlas = False


    if query_atlas and getattr(settings, "SKIP_ATLAS_FORCED_PHOT", False):
        logger.info(
            "SKIP_ATLAS_FORCED_PHOT is set---not queuing ATLAS forced "
            f"photometry for {target.name}"
        )
        query_atlas = False

    if query_atlas:
        logger.info(
            "Asynchronously obtaining ATLAS forced photometry with "
            f"days_ago = {min(days_ago_max, days_ago):.2f}"
        )
        async_atlas_query.using(
            priority=queue_priority  # this sets the priority to whatever is passed in
        ).enqueue(
            min_date_mjd=Time.now().mjd-min(
                days_ago_max, days_ago
            ),  # this min ensures we never query more than days_ago_max
            max_date_mjd=Time.now().mjd,
            target_id=target.id,
            data_product_type="atlas_photometry"
        )

    return created_new_tns_phot


def detect_flare(
    postphot: Optional[pd.DataFrame],
    baseline: dict,
    corroboration_window_days: float = 0.5,
    pair_max_gap_days: float = 0.0,
):
    # each night's peak corroborated significance, capped by its better adjacent observed
    # night when one lies within pair_max_gap_days, and an isolated night counts as it is.
    phot = _flare_significance_series(postphot, baseline, corroboration_window_days)
    if phot is None:
        return np.nan, None
    night = np.floor(phot.mjd.to_numpy(dtype=float)) if "mjd" in phot.columns else np.arange(len(phot))
    peaks = phot.significance_corroborated.groupby(night).idxmax()  # sorted by night
    nights = peaks.index.to_numpy(dtype=float)
    nightly = phot.significance_corroborated.loc[peaks].to_numpy()
    best, limiting = -np.inf, 0
    for i in range(len(nightly)):
        near = [j for j in (i - 1, i + 1)
                if 0 <= j < len(nightly) and abs(nights[j] - nights[i]) <= pair_max_gap_days]
        j = max(near, key=lambda n: nightly[n]) if near else i
        weaker = i if nightly[i] <= nightly[j] else j
        if nightly[weaker] > best:
            best, limiting = nightly[weaker], weaker
    return float(best), phot.loc[peaks.iloc[limiting]]

def _flare_significance_series(
    postphot: Optional[pd.DataFrame],
    baseline: dict,
    corroboration_window_days: float = 0.5,
) -> Optional[pd.DataFrame]:
    # Returns list of photometry points --> z-scores compared to pre-merger baseline
    if postphot is None or not len(postphot) or not baseline:
        return None

    phot = postphot[~postphot.upperlimit]
    phot = phot[phot["filter"].isin(baseline.keys())]
    if not len(phot):
        return None

    # Adding photometry error with baseline's error in quadrature
    # significance is just a z-score
    significance = [
        (baseline[row["filter"]]["mag"] - row.mag)
        / np.sqrt(baseline[row["filter"]]["std"] ** 2 + row.magerr**2)
        for _, row in phot.iterrows()
    ]
    phot = phot.assign(significance=significance)
    return phot.assign(
        significance_corroborated=_corroborated_significance(
            phot, corroboration_window_days
        )
    )

def _corroborated_significance(
    phot: pd.DataFrame, window_days: float
) -> np.ndarray:
    sig = phot.significance.to_numpy(dtype=float)

    times = None
    for col in ("mjd", "dt"):
        if col in phot.columns:
            times = phot[col].to_numpy(dtype=float)
            break
    if times is None:
        # Only hand-built frames reach this; real photometry always carries mjd.
        return sig

    filters = phot["filter"].to_numpy()
    out = np.empty(sig.size, dtype=float)
    for i in range(sig.size):
        near = (filters == filters[i]) & (np.abs(times - times[i]) <= window_days)
        out[i] = np.median(sig[near])
    return out

def _robust_scatter(mags: np.ndarray, errs: np.ndarray) -> Tuple[float, float]:
    median_mag = float(np.median(mags))
    # 1.4826 rescales the MAD to a Gaussian sigma for normally distributed data
    robust_std = 1.4826 * float(np.median(np.abs(mags - median_mag)))
    median_err = float(np.median(errs))
    return max(robust_std, median_err), median_err


def fit_agn_baseline(
    prephot: Optional[pd.DataFrame], min_baseline_pts: int = 2,
) -> dict:
    # baseline has keys of filters, and the values are a dictionary that
    # includes the median magnitude, and a measure of the deviation of points
    # which is photometric errors or adjusted-MAD
    baseline = {}
    # prephot is all of the photometry data before GW detection
    if prephot is None or not len(prephot):
        return baseline

    phot = prephot[~prephot.upperlimit]
    for filt, group in phot.groupby("filter"):
        mags = group.mag.to_numpy(dtype=float)
        if len(mags) < min_baseline_pts:
            continue
        median_mag = float(np.median(mags))
        robust_std, median_err = _robust_scatter(
            mags, group.magerr.to_numpy(dtype=float)
        )
        baseline[filt] = dict(
            mag=median_mag, std=robust_std, n=int(len(mags)), median_err=median_err,
        )
    return baseline


def _detections_for_fit(allphot, snr_min, filt=None):
    """
    The detections (no upper limits) with SNR >= snr_min in the filter(s) we
    use for the light curve analysis, or None if there aren't any to use
    """
    if allphot is None:  # this is if there is no photometry
        return None

    # we need to toss out (1) upper limits (2) detections below a SNR threshold
    phot = allphot[~allphot.upperlimit]
    phot = phot[phot.snr >= snr_min]
    if not len(phot):
        # then there is no photometry for this object and we're done!
        return None

    # find the filter we will use for the photometry analysis
    if filt is None:
        for filt in FILTER_PRIORITY_ORDER:
            if filt in phot["filter"].values:
                break
        else:
            # This target does not have any photometry with the correct filters!
            return None

    # now filter down the photometry
    if isinstance(filt, list) or isinstance(filt, set):
        phot = phot[phot["filter"].isin(filt)]
    elif filt != "all" and isinstance(filt, str):
        phot = phot[phot["filter"] == filt]
    return phot


def _fit_peak_and_decay(phot, t_pre, t_post, min_time_separation, target_id):
    """
    Fit the light curve for its peak time and decay rate. Returns
    (model, best_fit_params, max_time, decay_rate), or None when there is too
    little photometry or the fit fails
    """
    # has to be at least 2 distinct EPOCHS before t_post to fit powerlaw
    _in_window = phot.dt[phot.dt < t_post]
    if _in_window.nunique() <= 1:
        return None

    try:
        return estimate_max_find_decay_rate(
            phot.dt,
            phot.mag,
            phot.magerr,
            t_pre=t_pre,
            t_post=t_post,
            min_time_separation=min_time_separation,
        )
    except RuntimeError as exc:
        logger.warning(
            "Not setting peak_time or decay_rate for target %s: %s",
            target_id,
            exc,
        )
        return None


def _score_phot(allphot, target, nonlocalized_event, param_ranges, filt=None):

    # allphot will have already been filtered not to extend beyond param_ranges['t_post']
    phot = _detections_for_fit(allphot, param_ranges["phot_score_snr_min"], filt)
    if phot is None:
        # no usable photometry, so we return a score of 1
        return 1, None, None, None, None, None

    # if we've made it to this point we have at least one detection so
    # we can calculate the luminosity
    from .scoring import (  # import within function to avoid circular import error
        get_eventcandidate_default_distance,
    )

    dist, _ = get_eventcandidate_default_distance(
        target.id, nonlocalized_event.event_id
    )
    lum = compute_peak_lum(phot.mag, phot.magerr, phot["filter"].tolist(), dist * u.Mpc)

    phot_score = 1
    if lum is not None and (
        lum < param_ranges["lum_max"][0] or lum > param_ranges["lum_max"][1]
    ):
        phot_score *= PHOT_SCORE_MIN

    # then we can only do the next stuff if there is more than one photometry point
    # at this filter
    fit = _fit_peak_and_decay(
        phot,
        t_pre=param_ranges["t_pre"],
        t_post=param_ranges["t_post"],
        min_time_separation=param_ranges["min_time_separation"],
        target_id=target.id,
    )
    if fit is None:
        return phot_score, lum, None, None, None, None
    _model, _best_fit_params, max_time, decay_rate = fit

    # check if these are within the appropriate ranges
    if (
        max_time < param_ranges["peak_time"][0]
        or max_time > param_ranges["peak_time"][1]
    ):
        # this is to make sure we don't bias the score if there are no observations in the peak_time time range
        if phot.dt.min() > param_ranges["peak_time"][1]:
            max_time = None
        else:
            phot_score *= PHOT_SCORE_MIN

    if (
        decay_rate < param_ranges["decay_rate"][0]
        or decay_rate > param_ranges["decay_rate"][1]
    ):
        phot_score *= PHOT_SCORE_MIN

    return phot_score, lum, max_time, decay_rate, _model, _best_fit_params


def basic_light_curve_metrics(target_id: int) -> Optional[dict]:
    """
    The light curve metrics (peak luminosity, rise time, decay rate) for a
    target without needing a GW event, measured from the target's own t0 (see
    `estimate_t0`) with the BASIC_LC_* settings. Nothing is scored.

    Returns None when the target has no detections, otherwise a dict with
    `t0` (MJD), `t0_is_fallback`, `lum` (erg/s, None without a distance),
    `peak_time` (days since t0) and `decay_rate` (mag/day), the last two None
    when the light curve can't be fit
    """
    from .scoring import target_default_distance  # avoid circular import

    photdf = load_phot_df(target_id)
    t0, t0_is_fallback = estimate_t0(photdf, BASIC_LC_SNR_MIN)
    if t0 is None:
        return None

    photdf["dt"] = photdf.mjd - t0
    photdf = drop_unreliable_forced_phot(photdf)
    photdf = photdf[
        (photdf.dt >= BASIC_LC_T_PRE) & (photdf.dt <= BASIC_LC_T_POST)
    ]
    phot = _detections_for_fit(photdf, BASIC_LC_SNR_MIN, OPTICAL_FILTS)
    if phot is None or not len(phot):
        return None

    dist, _ = target_default_distance(target_id)
    lum = None
    if dist is not None:
        lum = compute_peak_lum(
            phot.mag, phot.magerr, phot["filter"].tolist(), dist * u.Mpc
        )

    peak_time = decay_rate = None
    fit = _fit_peak_and_decay(
        phot,
        t_pre=BASIC_LC_T_PRE,
        t_post=BASIC_LC_T_POST,
        min_time_separation=BASIC_LC_MIN_TIME_SEPARATION,
        target_id=target_id,
    )
    if fit is not None:
        _, _, peak_time, decay_rate = fit

    return dict(
        t0=t0,
        t0_is_fallback=t0_is_fallback,
        lum=lum,
        peak_time=peak_time,
        decay_rate=decay_rate,
    )


# light curve metrics only change with the cache key, so this just ages out
# keys for targets nobody is looking at anymore
BASIC_LC_CACHE_TIMEOUT = 7 * 24 * 3600  # seconds
# distinguishes "not cached" from a cached None (a target with no detections)
BASIC_LC_CACHE_MISS = object()


def cached_basic_light_curve_metrics(target):
    """`basic_light_curve_metrics` for this target, cached until its
    photometry, redshift or host galaxies change"""
    phot = PhotometryReducedDatum.objects.filter(target_id=target.id).aggregate(
        n=Count("id"), last_id=Max("id"), last_time=Max("timestamp")
    )
    hosts = TargetExtra.objects.filter(
        target_id=target.id, key="Host Galaxies"
    ).values_list("value", flat=True).first()
    fingerprint = hashlib.sha256(
        repr((phot, target.redshift, hosts)).encode()
    ).hexdigest()
    key = f"basic_lc_metrics:{target.id}:{fingerprint}"

    metrics = cache.get(key, BASIC_LC_CACHE_MISS)
    if metrics is BASIC_LC_CACHE_MISS:
        metrics = basic_light_curve_metrics(target.id)
        cache.set(key, metrics, BASIC_LC_CACHE_TIMEOUT)
    return metrics
