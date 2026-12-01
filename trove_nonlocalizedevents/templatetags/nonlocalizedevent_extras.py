from django import template
from django.db.models import Max, Count
from tom_nonlocalizedevents.models import NonLocalizedEvent
from trove_nonlocalizedevents.templatetags.skymap_extras import get_preferred_localization
import math
from trove_nonlocalizedevents.permissions import nonlocalizedevents_for_user

register = template.Library()

SI_PREFIXES = ["", "k", "M", "G", "T", "P", "E", "Z", "Y", "R", "Q"]


@register.filter
def format_inverse_far_yr(far):
    if not far:
        return ""
    inv_far = 1.0 / far
    if inv_far > 1.0:
        log1000 = math.log10(inv_far) / 3.0
        i = int(log1000)
        if i < len(SI_PREFIXES):
            inv_far *= 1000.0**-i
            unit = SI_PREFIXES[i] + "yr"
        else:
            unit = "yr"
    else:  # convert to days
        inv_far *= 365.25
        unit = "d"
    if inv_far >= 1000.0:
        return f"{inv_far:.0e} {unit}"
    elif inv_far > 10.0:
        return f"{inv_far:.0f} {unit}"
    else:
        return f"{inv_far:.1f} {unit}"


@register.filter
def format_inverse_far(far):
    if not far:
        return ""
    far_yr = far / 3.168808781402895e-08  # 1/Hz to 1/yr
    return format_inverse_far_yr(far_yr)


@register.filter
def format_distance(localization):
    if localization is None or isinstance(localization, str) or not localization.distance_mean:
        return ""  # protect agains some weird localizations
    dist_mean = localization.distance_mean
    dist_std = localization.distance_std
    if localization.distance_mean < 1000.0:
        unit = "Mpc"
    else:
        dist_mean /= 1000.0
        dist_std /= 1000.0
        unit = "Gpc"
    return (
        f"{dist_mean:.0f} ± {dist_std:.0f} {unit}" if dist_mean > 10.0 else f"{dist_mean:.1f} ± {dist_std:.1f} {unit}"
    )


@register.filter
def format_area(area):
    unit = "deg²"
    if area < 1.0:
        area *= 3600.0
        unit = "arcmin²"
    if area < 1.0:
        area *= 3600.0
        unit = "arcsec²"
    if area >= 10.0:
        return f"{area:.0f} {unit}"
    else:
        return f"{area:.1f} {unit}"


@register.filter
def last_sequence(event):
    """The event's newest EventSequence, read from the prefetch cache.

    ``event.sequences.last`` issues a fresh query per row even when the
    sequences are prefetched, which is what made this page N+1.
    """
    sequences = event.sequences.all()
    return sequences[len(sequences) - 1] if sequences else None


@register.filter
def get_most_likely_class(details):
    if not details:
        return
    elif "search" in details and details["search"] == "SSM":
        return details["search"]
    elif "group" in details and details["group"] == "CBC":
        classification = details["classification"]
        return max(classification, key=classification.get)
    elif "group" not in details:
        # Noah -- This feels somewhat dangerous of an elif statement
        # BUT, I think these are only ever EP or IceCube events, unless we start
        # listening to something else.
        # I checked the Hermes schemas for GW events, GRBs, and Neutrinos and
        # as far as I can tell only EP and neutrino events don't have this "group"
        # and we can distinguish between them as follows
        if "instrument" in details and details["instrument"] == "WXT":
            return "FXT"
        elif "messenger" in details and details["messenger"] == "Neutrino":
            return "neutrino"
        else:
            return ""
    else:  # then this is a gamma-ray burst
        return details["group"]


@register.filter
def percentformat(value, d=0):
    try:
        return f"{float(value):.{d}%}"
    except ValueError:
        return value


@register.filter
def millisecondformat(value, d=0):
    try:
        return f"{value * 1000.0:.{d}f} ms"
    except ValueError:
        return value


@register.filter
def truncate(string, length=5):
    if string is None:
        return ""
    if len(string) > length:
        return string[: length - 1] + "."
    else:
        return string


@register.filter
def sort_localizations(localizations):
    return localizations.annotate(Max("sequences__sequence_id")).order_by("sequences__sequence_id__max")


@register.inclusion_tag("tom_nonlocalizedevents/partials/nonlocalizedevent_details.html", takes_context=True)
def nonlocalizedevent_details(context, localization=None):
    print("Loading nonlocalizedevent details")
    if localization is None:
        event_id = context["request"].GET.get("nonlocalizedevent")
        if event_id is None:
            return
        nle = NonLocalizedEvent.objects.get(id=event_id)
        sequence = nle.sequences.last()
        localization = get_preferred_localization(nle)
    elif localization.external_coincidences.exists():
        sequence = localization.external_coincidences.last().sequences.last()
    else:
        sequence = localization.sequences.last()

    if sequence.nonlocalizedevent.event_type == NonLocalizedEvent.NonLocalizedEventType.GRAVITATIONAL_WAVE:
        if sequence.details["group"] == "CBC":
            details_to_display = [
                [
                    (
                        "Event Type",
                        f"{sequence.nonlocalizedevent.event_type} {sequence.details['group']}",
                    ),
                    ("Instrument", "+".join(sequence.details["instruments"])),
                    ("50% Area", format_area(localization.area_50)),
                    ("90% Area", format_area(localization.area_90)),
                ],
                [
                    ("1/FAR", format_inverse_far(sequence.details["far"])),
                    ("Distance", format_distance(localization)),
                ]
                + [(prop, f"{prob:.0%}") for prop, prob in sequence.details["properties"].items()],
                [
                    (classification, f"{prob:.0%}")
                    for classification, prob in sequence.details["classification"].items()
                ],
            ]
        elif sequence.details["group"] == "Burst":
            details_to_display = [
                [
                    (
                        "Event Type",
                        f"{sequence.nonlocalizedevent.event_type} {sequence.details['group']}",
                    ),
                    ("Instrument", "+".join(sequence.details["instruments"])),
                    ("50% Area", format_area(localization.area_50)),
                    ("90% Area", format_area(localization.area_90)),
                ],
                [
                    ("1/FAR", format_inverse_far(sequence.details["far"])),
                    ("Duration", millisecondformat(sequence.details["duration"])),
                    ("Frequency", f"{sequence.details['central_frequency']:.0f} Hz"),
                ],
            ]
        else:
            details_to_display = []
    elif sequence.nonlocalizedevent.event_type == NonLocalizedEvent.NonLocalizedEventType.GAMMA_RAY_BURST:
        details_to_display = [
            [
                ("Event Type", sequence.nonlocalizedevent.event_type),
                ("Instrument", sequence.details["notice_type"].split()[0]),
                ("50% Area", format_area(localization.area_50)),
                ("90% Area", format_area(localization.area_90)),
            ],
            [
                (
                    "Significance",
                    sequence.details["data_signif"].replace(" [sigma]", "σ"),
                ),
                (
                    "Interval",
                    millisecondformat(float(sequence.details["data_interval"].split()[0])),
                ),
                (
                    "Energy",
                    "[" + sequence.details["e_range"].replace(" -", ",").replace("]", "").replace(" [", "] "),
                ),
            ],
        ]
    elif sequence.nonlocalizedevent.event_type == NonLocalizedEvent.NonLocalizedEventType.UNKNOWN:  # Einstein probe
        details_to_display = [
            [
                ("Event Type", "X-ray Transient"),
                ("Instrument", sequence.details["instrument"]),
                ("50% Area", format_area(localization.area_50)),
                ("90% Area", format_area(localization.area_90)),
            ],
            [
                ("Image S/N", sequence.details["image_snr"]),
                ("Count Rate", f"{sequence.details['net_count_rate']} s⁻¹"),
                ("Energy", f"{sequence.details['image_energy_range']} keV"),
            ],
        ]
    elif sequence.nonlocalizedevent.event_type == NonLocalizedEvent.NonLocalizedEventType.NEUTRINO:
        details_to_display = [
            [
                ("Event Type", f"Neutrino {sequence.details['notice_type'].title()}"),
                ("50% Area", format_area(localization.area_50)),
                ("90% Area", format_area(localization.area_90)),
            ],
            [
                ("1/FAR", format_inverse_far_yr(sequence.details["far"])),
                ("Energy", f"{sequence.details['energy']:.0f} TeV"),
                ("Signalness", percentformat(sequence.details["signalness"])),
            ],
            [
                ("Date", sequence.details["time"][:10]),
                ("Time", sequence.details["time"][11:22]),
            ],
        ]
    else:
        details_to_display = []
    print("Finished loading NLE details")
    return {"details": details_to_display}


@register.inclusion_tag("trove_nonlocalizedevents/partials/recent_nonlocalizedevents.html", takes_context=True)
def recent_gw_nonlocalizedevents_withcandidates(context, ncands_min=1, limit=5):
    """
    Displays a list of the most recently created GW nonlocalized events in the
    TOM, with at least `ncands_min` candidates, up to the given limit of rows,
    or 5 if not specified.
    """
    user = context["request"].user
    nles = NonLocalizedEvent.objects.annotate(candidate_count=Count("candidates"))

    return {
        "empty_database": not NonLocalizedEvent.objects.exists(),
        "authenticated": user.is_authenticated,
        "nonlocalizedevents": nonlocalizedevents_for_user(
            user, nles.filter(event_type="GW", candidate_count__gte=ncands_min)
        ).order_by("-event_id")[:limit],
    }


@register.filter
def event_id_from_pk(pk):
    return NonLocalizedEvent.objects.get(pk=pk).event_id


@register.filter
def event_type_from_pk(pk):
    return NonLocalizedEvent.objects.get(pk=pk).event_type


@register.filter
def gracedb_url_from_pk(pk):
    return NonLocalizedEvent.objects.get(pk=pk).gracedb_url


@register.filter
def treasuremap_url_from_pk(pk):
    return NonLocalizedEvent.objects.get(pk=pk).treasuremap_url


@register.filter
def hermes_url_from_pk(pk):
    return NonLocalizedEvent.objects.get(pk=pk).hermes_url

@register.filter
def gcn_url_from_pk(pk):
    event_id = event_id_from_pk(pk)
    return f"https://gcn.nasa.gov/circulars/events/ligovirgokagra-{event_id.lower()}/"
