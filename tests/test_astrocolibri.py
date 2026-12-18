"""
Unit tests for the Astro-COLIBRI ingestion (trove_targets/astrocolibri.py), the
ingest_astrocolibri management command and the Query Astro-COLIBRI button.

Nothing here queries Astro-COLIBRI or uses the database.
"""
import copy
from contextlib import nullcontext
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

# a candidate from the Astro-COLIBRI /followup_candidates response for S250206dm
CANDIDATE = {
    "aliases": ["AT2025ber"],
    "classification": "",
    "classification_report_id": "",
    "classification_source": "",
    "dec": -69.528969,
    "history": [
        {
            "classification": "",
            "contested": False,
            "date": "2025-02-11T15:01:05Z",
            "observatory": "SOAR",
            "reason": "",
            "report_id": "39286",
            "status": "candidate",
            "status_rule": "",
            "verdict": "reported",
        }
    ],
    "id": "2025ber",
    "kind": "optical",
    "name": "AT 2025ber",
    "name_generated": False,
    "points": [
        {"filter": "i", "flux": None, "flux_unit": None, "mag": 22.0, "mag_err": 0.2,
         "observation_uid": "39286:0", "observatory": "SOAR 4.1-meter telescope", "origin": "gcn",
         "report_id": "39286", "t_s": 9269.561035, "time_utc": "2025-02-07T00:00:00Z", "upper_limit": False},
        {"filter": "g", "flux": None, "flux_unit": None, "mag": 22.4, "mag_err": None,
         "observation_uid": "39286:1", "observatory": "SOAR 4.1-meter telescope", "origin": "gcn",
         "report_id": "39286", "t_s": 9269.561035, "time_utc": "2025-02-07T00:00:00Z", "upper_limit": True},
        {"filter": "i", "flux": None, "flux_unit": None, "mag": 22.2, "mag_err": None,
         "observation_uid": "39286:2", "observatory": "SOAR 4.1-meter telescope", "origin": "gcn",
         "report_id": "39286", "t_s": 182069.561035, "time_utc": "2025-02-09T00:00:00Z", "upper_limit": True},
        {"filter": "H", "flux": None, "flux_unit": None, "mag": 23.0, "mag_err": None,
         "observation_uid": "39303:0", "observatory": "Blanco 4-m telescope", "origin": "gcn",
         "report_id": "39303", "t_s": 432000.0, "time_utc": "2025-02-11T21:25:30.438965Z", "upper_limit": True},
        {"filter": "g", "flux": None, "flux_unit": None, "mag": 23.5, "mag_err": None,
         "observation_uid": "39286:3", "observatory": "DELVE", "origin": "gcn",
         "report_id": "39286", "t_s": None, "time_utc": None, "upper_limit": True},
    ],
    "pos_err_arcsec": None,
    "position_source": "tns",
    "ra": 247.96,
    "reason": "",
    "redshift": None,
    "redshift_report_id": "",
    "redshift_reported": None,
    "redshift_source": "",
    "report_ids": ["39286", "39303"],
    "status": "candidate",
    "status_excerpt": "",
    "status_report_id": None,
    "status_rule": "",
    "timeline": [
        {"classification": "", "date": "2025-02-11T15:01:05Z",
         "excerpt": "we find one low significance candidate, AT2025ber",
         "observatory": "SOAR", "origin": "gcn", "reason": "", "report_id": "39286", "source": "",
         "subject": "LIGO/Virgo/KAGRA S250206dm: SOAR observations",
         "url": "https://gcn.nasa.gov/circulars/39286", "verdict": "reported"},
        {"classification": "", "date": "2025-02-12T19:45:10Z",
         "excerpt": "We do not detect any emission at the site of AT2025ber",
         "observatory": "CTIO", "origin": "gcn", "reason": "", "report_id": "39303", "source": "",
         "subject": "LIGO/Virgo/KAGRA S250206dm: NEWFIRM NIR Follow-up of AT2025ber",
         "url": "https://gcn.nasa.gov/circulars/39303", "verdict": "observed"},
    ],
}

CREDIT = "Astro-COLIBRI (https://astro-colibri.com/; Reichherzer et al. 2021; Schüssler et al. 2026)"


@pytest.fixture
def cand():
    return copy.deepcopy(CANDIDATE)


@pytest.fixture
def ac():
    from trove_targets import astrocolibri
    return astrocolibri


class TestNames:

    def test_tns_name_drops_the_space(self, ac, cand):
        assert ac.candidate_tns_name(cand) == "AT2025ber"

    @pytest.mark.parametrize("name", ["GOTO2025abc", "S250206dm-C1", "Swift J1234.5+6789", ""])
    def test_not_a_tns_name(self, ac, cand, name):
        cand["name"] = name
        assert ac.candidate_tns_name(cand) is None

    def test_generated_name_is_not_a_tns_name_but_is_an_alias(self, ac, cand):
        cand["name"] = "2025xyz"
        cand["name_generated"] = True
        assert ac.candidate_tns_name(cand) is None
        assert "2025xyz" in ac.candidate_names(cand)

    def test_candidate_names(self, ac, cand):
        assert ac.candidate_names(cand) == ["AT 2025ber", "AT2025ber"]

    def test_add_aliases_skips_names_the_target_has(self, ac):
        target = MagicMock()
        target.name = "AT2025ber"
        target.aliases.values_list.return_value = ["ZTF25aaaaaaa"]
        with patch.object(ac, "TargetName") as TargetName, \
                patch.object(ac.transaction, "atomic", return_value=nullcontext()):
            n = ac.add_aliases(target, ["AT 2025ber", "AT2025ber", "ztf25aaaaaaa", "GOTO25abc", "GOTO25abc"])
        assert n == 1
        TargetName.objects.create.assert_called_once_with(name="GOTO25abc", target=target)


class TestCoordinateName:

    @pytest.mark.parametrize("ra, dec, name", [
        (58.986375, -34.577777777777776, "J03555673-3434400"),  # 03:55:56.73 -34:34:40.0
        (247.96, -69.528969, "J16315040-6931442"),
        (0.0, 0.0, "J00000000+0000000"),
        (359.9999999, 89.99999999, "J23595999+8959599"),  # truncated, not rounded up to 24h / 90 deg
        (10.0, -0.01, "J00400000-0000360"),
    ])
    def test_coordinate_name(self, ac, ra, dec, name):
        assert ac.coordinate_name(ra, dec) == name


class TestMatching:

    def test_coordinate_match_wins(self, ac, cand):
        coord_target = MagicMock()
        with patch.object(ac, "cone_search_filter") as cone, patch.object(ac, "Target") as Target:
            cone.return_value.order_by.return_value.first.return_value = coord_target
            assert ac.match_or_create_target(cand) == (coord_target, False)
        Target.objects.filter.assert_not_called()

    def test_tns_name_match(self, ac, cand):
        name_target = MagicMock()
        with patch.object(ac, "cone_search_filter") as cone, patch.object(ac, "Target") as Target:
            cone.return_value.order_by.return_value.first.return_value = None
            Target.objects.filter.return_value.first.return_value = name_target
            assert ac.match_or_create_target(cand) == (name_target, False)
        Target.objects.filter.assert_called_once_with(name__regex=r"^[^0-9]*2025ber$")

    def test_creates_new_target(self, ac, cand):
        with patch.object(ac, "cone_search_filter") as cone, patch.object(ac, "Target") as Target:
            cone.return_value.order_by.return_value.first.return_value = None
            Target.objects.filter.return_value.first.return_value = None
            target, created = ac.match_or_create_target(cand)
        assert created
        Target.assert_called_once_with(name="AT2025ber", type="SIDEREAL", ra=247.96, dec=-69.528969, epoch=2000.0)
        target.save.assert_called_once()

    def test_creates_new_target_with_coordinate_name(self, ac, cand):
        cand.update(name="source 1, GCN 39258", name_generated=True)
        with patch.object(ac, "cone_search_filter") as cone, patch.object(ac, "Target") as Target:
            cone.return_value.order_by.return_value.first.return_value = None
            _, created = ac.match_or_create_target(cand)
        assert created
        assert Target.call_args.kwargs["name"] == "J16315040-6931442"

    @pytest.mark.parametrize("name", ["FRB 20250206A", "FRB20250206A"])
    def test_creates_new_frb_target_with_its_iau_name(self, ac, cand, name):
        cand.update(name=name, kind="frb")
        with patch.object(ac, "cone_search_filter") as cone, patch.object(ac, "Target") as Target:
            cone.return_value.order_by.return_value.first.return_value = None
            _, created = ac.match_or_create_target(cand)
        assert created
        assert Target.call_args.kwargs["name"] == name

    def test_generated_frb_like_name_gets_coordinate_name(self, ac, cand):
        cand.update(name="FRB 20250206A", name_generated=True)
        assert ac.candidate_frb_name(cand) is None

    def test_no_position_and_no_name_match(self, ac, cand):
        cand["ra"] = cand["dec"] = None
        with patch.object(ac, "cone_search_filter") as cone, patch.object(ac, "Target") as Target:
            Target.objects.filter.return_value.first.return_value = None
            assert ac.match_or_create_target(cand) == (None, False)
        cone.assert_not_called()
        Target.assert_not_called()


class TestPhotometry:

    def _add(self, ac, cand, event_time=None):
        target = MagicMock()
        with patch.object(ac, "PhotometryReducedDatum") as PRD:
            PRD.side_effect = lambda **kwargs: kwargs
            PRD.objects.filter.return_value.count.side_effect = [10, 13]
            n = ac.add_photometry(target, cand, event_time)
        datums = PRD.objects.bulk_create.call_args.args[0] if PRD.objects.bulk_create.called else []
        return n, datums

    def test_points(self, ac, cand):
        n, datums = self._add(ac, cand)
        assert n == 3  # new rows counted before and after the insert
        # the DELVE point has no time, so it's skipped
        assert len(datums) == 4
        detection = datums[0]
        assert detection["brightness"] == 22.0 and detection["brightness_error"] == 0.2
        assert "limit" not in detection
        assert detection["source_name"] == "GCN 39286"
        assert detection["telescope"] == "SOAR 4.1-meter telescope"
        assert detection["source_location"] == "https://gcn.nasa.gov/circulars/39286"
        assert detection["timestamp"] == datetime(2025, 2, 7, tzinfo=timezone.utc)
        assert datums[1]["limit"] == 22.4 and "brightness" not in datums[1]

    def test_time_from_t_s(self, ac, cand):
        cand["points"] = [dict(cand["points"][0], time_utc=None, t_s=3600.0)]
        event_time = datetime(2025, 2, 6, tzinfo=timezone.utc)
        _, datums = self._add(ac, cand, event_time)
        assert datums[0]["timestamp"] == datetime(2025, 2, 6, 1, tzinfo=timezone.utc)

    def test_flux_only_points_are_skipped(self, ac, cand):
        cand["points"] = [dict(cand["points"][0], mag=None, mag_err=None, flux=120.0, flux_unit="uJy")]
        n, datums = self._add(ac, cand)
        assert n == 0 and datums == []

    def test_non_gcn_source_name(self, ac, cand):
        cand["points"] = [dict(cand["points"][0], origin="user_report", report_id="abc123")]
        _, datums = self._add(ac, cand)
        assert datums[0]["source_name"] == "Astro-COLIBRI report abc123"


class TestRedshiftAndClassification:

    def _target(self, redshift=None, classification=None):
        return MagicMock(redshift=redshift, classification=classification)

    def test_sets_redshift(self, ac, cand):
        cand.update(redshift=0.01, redshift_source="host_spec", redshift_report_id="39286")
        target = self._target()
        comments, changed = ac.update_redshift_and_classification(target, cand)
        assert changed and target.redshift == 0.01
        assert comments == [
            f"{CREDIT}: redshift set to z = 0.01 (luminosity distance 43.4 Mpc). Source: spectrum of the "
            "host galaxy, GCN 39286 (https://gcn.nasa.gov/circulars/39286)."
        ]

    def test_keeps_existing_redshift_and_notes_the_difference(self, ac, cand):
        cand.update(redshift=0.05, redshift_source="report", redshift_report_id="39303")
        target = self._target(redshift=0.048)
        comments, changed = ac.update_redshift_and_classification(target, cand)
        assert not changed and target.redshift == 0.048
        assert comments == [
            f"{CREDIT}: reports redshift z = 0.05 (source: follow-up report, GCN 39303 "
            "(https://gcn.nasa.gov/circulars/39303)). TROVE keeps z = 0.048."
        ]

    def test_same_redshift_no_comment(self, ac, cand):
        cand.update(redshift=0.05, redshift_source="report")
        assert ac.update_redshift_and_classification(self._target(redshift=0.05), cand) == ([], False)

    @pytest.mark.parametrize("extra", [
        {"redshift_source": "tns"},
        {"redshift_reported": {"values": ["0.1"], "limit": "<"}},
        {"redshift_reported": {"values": ["0.1", "0.2"], "is_range": True}},
    ])
    def test_skipped_redshifts(self, ac, cand, extra):
        cand.update(redshift=0.1, **extra)
        target = self._target()
        assert ac.update_redshift_and_classification(target, cand) == ([], False)
        assert target.redshift is None

    def test_sets_classification(self, ac, cand):
        cand.update(classification="SN Ia", classification_source="report", classification_report_id="39303")
        target = self._target()
        comments, changed = ac.update_redshift_and_classification(target, cand)
        assert changed and target.classification == "SN Ia"
        assert comments == [
            f'{CREDIT}: classification set to "SN Ia". Source: GCN 39303 (https://gcn.nasa.gov/circulars/39303).'
        ]

    def test_keeps_existing_classification(self, ac, cand):
        cand.update(classification="SN II", classification_source="report", classification_report_id="39303")
        target = self._target(classification="SN Ia")
        comments, changed = ac.update_redshift_and_classification(target, cand)
        assert not changed and target.classification == "SN Ia"
        assert comments[0].endswith('TROVE keeps "SN Ia".')

    def test_tns_classification_skipped(self, ac, cand):
        cand.update(classification="SN Ia", classification_source="tns")
        assert ac.update_redshift_and_classification(self._target(), cand) == ([], False)


class TestComments:

    def test_created_comment(self, ac, cand):
        assert ac.created_comment(cand, "S250206dm") == (
            f'{CREDIT}: target created from candidate "AT 2025ber" (id 2025ber) for S250206dm. '
            "Reported in GCN 39286 (https://gcn.nasa.gov/circulars/39286), "
            "GCN 39303 (https://gcn.nasa.gov/circulars/39303)."
        )

    def test_history_comment(self, ac, cand):
        assert ac.history_comments(cand) == [
            f"{CREDIT}: 2025-02-11 15:01 UTC, SOAR, GCN 39286 (https://gcn.nasa.gov/circulars/39286) "
            'reports it as a new candidate. Status: candidate. Quote: "we find one low significance candidate, AT2025ber"'
        ]

    def test_history_comment_reason_and_contested(self, ac, cand):
        cand["history"][0].update(verdict="rules_out", status="ruled_out", reason="moving_object", contested=True)
        (comment,) = ac.history_comments(cand)
        assert "rules out a link to the event. Status: ruled out. Reason: moving object. The reports disagree." in comment

    def test_history_rule_and_override(self, ac, cand):
        cand["history"] = [
            {"date": "2025-02-12T10:00:00Z", "kind": "rule", "report_id": "", "status": "disfavoured",
             "status_rule": "discovered_before_event"},
            {"date": "2025-02-13T10:00:00Z", "kind": "override", "report_id": "", "status": "counterpart"},
        ]
        cand["override"] = {"status": "counterpart", "note": "confirmed by spectroscopy"}
        assert ac.history_comments(cand) == [
            f"{CREDIT}: 2025-02-12 10:00 UTC, status set to disfavoured by a rule: discovered more than 1 h before the event.",
            f"{CREDIT}: 2025-02-13 10:00 UTC, status corrected to counterpart by an administrator. "
            "Note: confirmed by spectroscopy",
        ]

    def test_every_comment_credits_astrocolibri(self, ac, cand):
        cand.update(redshift=0.01, redshift_source="host_spec", classification="SN Ia", classification_source="report")
        comments = [ac.created_comment(cand, "S250206dm")] + ac.history_comments(cand)
        comments += ac.update_redshift_and_classification(MagicMock(redshift=None, classification=None), cand)[0]
        assert len(comments) == 4
        assert all(comment.startswith(CREDIT) for comment in comments)

    def test_post_comments_skips_existing(self, ac):
        target = MagicMock(pk=7)
        with patch.object(ac, "ContentType"), patch.object(ac, "Comment") as Comment, \
                patch.object(ac, "get_bot_user") as get_bot_user:
            Comment.objects.filter.return_value.values_list.return_value = ["old"]
            assert ac.post_comments(target, ["old", "new", "new"]) == 1
        Comment.objects.create.assert_called_once()
        kwargs = Comment.objects.create.call_args.kwargs
        assert kwargs["comment"] == "new"
        assert kwargs["object_pk"] == "7"
        assert kwargs["user"] == get_bot_user.return_value
        assert kwargs["user_name"] == "Astro-COLIBRI (Bot)"


class TestIngest:

    def _patch_steps(self, ac, target, created, n_aliases=0, n_phot=0, changed=False, n_comments=0):
        return [
            patch.object(ac.transaction, "atomic", return_value=nullcontext()),
            patch.object(ac, "match_or_create_target", return_value=(target, created)),
            patch.object(ac, "add_aliases", return_value=n_aliases),
            patch.object(ac, "add_photometry", return_value=n_phot),
            patch.object(ac, "update_redshift_and_classification", return_value=([], changed)),
            patch.object(ac, "post_comments", return_value=n_comments),
            patch.object(ac, "target_post_save"),
        ]

    def _run(self, ac, cand, **kwargs):
        target = MagicMock()
        patches = self._patch_steps(ac, target, **kwargs)
        mocks = [p.start() for p in patches]
        try:
            ac.ingest_candidate(cand, "S250206dm", lookback_days_nle=5)
        finally:
            for p in patches:
                p.stop()
        return target, mocks[-1]

    def test_new_target_is_vetted_with_the_event(self, ac, cand):
        target, post_save = self._run(ac, cand, created=True)
        post_save.assert_called_once_with(target, created=True, lookback_days_nle=5, known_associated_nle_id="S250206dm")

    def test_unchanged_target_is_not_revetted(self, ac, cand):
        _, post_save = self._run(ac, cand, created=False)
        post_save.assert_not_called()

    def test_new_photometry_revets(self, ac, cand):
        _, post_save = self._run(ac, cand, created=False, n_phot=2)
        post_save.assert_called_once()

    def test_changed_values_are_saved_without_vetting_first(self, ac, cand):
        target, _ = self._run(ac, cand, created=False, changed=True)
        target.save.assert_called_once()

    def test_ingest_event_no_reports(self, ac):
        with patch.object(ac, "fetch_followup_candidates", return_value=None), \
                patch.object(ac, "ingest_candidate") as ingest_candidate:
            assert ac.ingest_event("S250206dm") == 0
        ingest_candidate.assert_not_called()

    def test_ingest_event_keeps_going_after_a_bad_candidate(self, ac, cand):
        registry = {"event_time_utc": "2025-02-06T21:25:30Z", "candidates": [cand, cand], "extraction": {}}
        with patch.object(ac, "fetch_followup_candidates", return_value=registry), \
                patch.object(ac, "ingest_candidate", side_effect=[ValueError("bad"), None]) as ingest_candidate:
            assert ac.ingest_event("S250206dm") == 2
        assert ingest_candidate.call_count == 2
        assert ingest_candidate.call_args.args[2] == datetime(2025, 2, 6, 21, 25, 30, tzinfo=timezone.utc)

    def test_fetch_uses_trigger_id(self, ac):
        with patch.object(ac, "Client") as Client:
            client = Client.return_value.__enter__.return_value
            client.get_followup_candidates.return_value = {"candidates": []}
            assert ac.fetch_followup_candidates("S250206dm") == {"candidates": []}
        client.get_followup_candidates.assert_called_once_with(trigger_id="S250206dm")

    def test_fetch_not_found(self, ac):
        from astrocolibri.exceptions import AstrocolibriNotFoundError
        with patch.object(ac, "Client") as Client:
            client = Client.return_value.__enter__.return_value
            client.get_followup_candidates.side_effect = AstrocolibriNotFoundError("no reports")
            assert ac.fetch_followup_candidates("S250206dm") is None


class TestIngestAstrocolibriCommand:

    def _command(self):
        from trove_targets.management.commands import ingest_astrocolibri
        return ingest_astrocolibri

    def test_single_event(self):
        cmd = self._command()
        with patch.object(cmd, "get_active_gw_events") as active, patch.object(cmd, "ingest_event") as ingest:
            cmd.Command().handle(event_id="S250206dm", async_processing=False)
        active.assert_not_called()
        ingest.assert_called_once_with("S250206dm", lookback_days_nle=10)

    def test_active_events_are_queued(self):
        cmd = self._command()
        with patch.object(cmd, "get_active_gw_events", return_value=["S1", "S2"]) as active, \
                patch.object(cmd, "ingest_event_task") as task:
            cmd.Command().handle(lookback_days_nle=3)
        active.assert_called_once_with(lookback_days=3)
        assert [c.args[0] for c in task.enqueue.call_args_list] == ["S1", "S2"]

    def test_stops_when_quota_is_used_up(self):
        from astrocolibri.exceptions import AstrocolibriError, AstrocolibriRateLimitError
        cmd = self._command()
        with patch.object(cmd, "get_active_gw_events", return_value=["S1", "S2", "S3", "S4"]), \
                patch.object(cmd, "ingest_event") as ingest:
            ingest.side_effect = [AstrocolibriError("server error"), 1, AstrocolibriRateLimitError("quota"), 1]
            cmd.Command().handle(async_processing=False)
        assert [c.args[0] for c in ingest.call_args_list] == ["S1", "S2", "S3"]


class TestQueryAstroColibriView:

    def _post(self, superuser=True, cooldown=False):
        from django.test import RequestFactory

        from trove_nonlocalizedevents import views

        request = RequestFactory().post("/", {"nonlocalizedevent": "12"})
        request.user = MagicMock(is_superuser=superuser, is_authenticated=True)
        nle = MagicMock(id=12, event_id="S250206dm")
        with patch.object(views, "get_object_or_404", return_value=nle), \
                patch.object(views, "cache") as cache, \
                patch.object(views, "messages") as messages, \
                patch.object(views, "astrocolibri_ingest_event_task") as task:
            cache.get.return_value = cooldown
            response = views.QueryAstroColibriView.as_view()(request)
        return response, task, messages, cache

    def test_queues_the_event(self):
        response, task, messages, cache = self._post()
        task.enqueue.assert_called_once_with("S250206dm")
        cache.set.assert_called_once()
        messages.success.assert_called_once()
        assert response.status_code == 302
        assert response.url.endswith("?nonlocalizedevent=12")

    def test_cooldown(self):
        _, task, messages, _ = self._post(cooldown=True)
        task.enqueue.assert_not_called()
        messages.warning.assert_called_once()

    def test_superusers_only(self):
        from django.core.exceptions import PermissionDenied
        with pytest.raises(PermissionDenied):
            self._post(superuser=False)
