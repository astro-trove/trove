"""
Tests for the /api/target/{name}/... endpoints in trove_targets/api.py.
"""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from ninja.errors import HttpError

from trove_targets import api as A


@pytest.fixture
def request_():
    user = MagicMock(email="me@example.com")
    user.get_username.return_value = "me"
    return SimpleNamespace(auth=user, META={"REMOTE_ADDR": "127.0.0.1"})


@pytest.fixture
def target():
    return SimpleNamespace(id=7, name="AT2025abc", ra=0.0, dec=0.0)


@pytest.fixture
def found(target):
    """Make every endpoint's target lookup return `target`"""
    with patch.object(A, "_get_target", return_value=target):
        yield target


def _te_filter(values):
    """A mock TargetExtra.objects.filter whose .first() has the value for the key"""
    def _filter(**kwargs):
        qs = MagicMock()
        value = values.get(kwargs.get("key"))
        qs.first.return_value = SimpleNamespace(value=value) if value is not None else None
        return qs
    return _filter


class TestGetTarget:
    def test_own_name_beats_aliases(self, request_):
        t = SimpleNamespace(name="AT2025abc")
        with patch.object(A, "targets_for_user", return_value=[t]) as tfu, \
                patch.object(A.Target.objects, "filter"):
            assert A._get_target(request_, "at2025abc") is t
        tfu.assert_called_once()  # never fell back to the aliases

    def test_falls_back_to_alias(self, request_):
        t = SimpleNamespace(name="AT2025abc")
        with patch.object(A, "targets_for_user", side_effect=[[], [t]]), \
                patch.object(A.Target.objects, "filter"), \
                patch.object(A.TargetName.objects, "filter"):
            assert A._get_target(request_, "ZTF25aaaaaaa") is t

    def test_not_found_is_404(self, request_):
        with patch.object(A, "targets_for_user", return_value=[]), \
                patch.object(A.Target.objects, "filter"), \
                patch.object(A.TargetName.objects, "filter"):
            with pytest.raises(HttpError) as e:
                A._get_target(request_, "nope")
        assert e.value.status_code == 404

    def test_ambiguous_alias_is_400(self, request_):
        ts = [SimpleNamespace(name="B"), SimpleNamespace(name="A")]
        with patch.object(A, "targets_for_user", side_effect=[[], ts]), \
                patch.object(A.Target.objects, "filter"), \
                patch.object(A.TargetName.objects, "filter"):
            with pytest.raises(HttpError) as e:
                A._get_target(request_, "shared-alias")
        assert e.value.status_code == 400
        assert "['A', 'B']" in str(e.value)


class TestStandardizeAssociations:
    def test_saved_row_matches_catalog_api_structure(self, target):
        saved = {
            "troveID": 1, "ID": "NGC 1", "PCC": 0.01, "Offset": 3.0, "RA": 0.0, "Dec": 0.001,
            "zErr": [0.1, 0.2], "z_neg_err": 0.1, "z_pos_err": 0.2, "DistErr": 5.0,
            "Source": "GLADE+",
        }
        with patch.object(A, "_catalog_class_names", return_value={"GLADE+": "GladePlus"}):
            row, = A._standardize_associations([saved], target)
        assert row["trove_uniq"] == 1 and row["name"] == "NGC 1" and row["pcc"] == 0.01
        assert row["ra"] == 0.0 and row["dec"] == 0.001
        assert row["z_err"] is None  # asymmetric, so it's in z_neg_err / z_pos_err
        assert (row["z_neg_err"], row["z_pos_err"]) == (0.1, 0.2)
        assert row["lumdist_err"] == 5.0
        assert row["catalog"] == "GladePlus"
        assert row["offset"] == 3.0  # saved offset is kept

    def test_offset_computed_when_missing_and_ang_dist_dropped(self, target):
        live = {"name": "x", "ra": 0.0, "dec": 1 / 3600, "ang_dist": 1 / 3600, "catalog": "Milliquas"}
        with patch.object(A, "_catalog_class_names", return_value={}):
            row, = A._standardize_associations([live], target)
        assert row["offset"] == pytest.approx(1.0)
        assert "ang_dist" not in row
        assert row["catalog"] == "Milliquas"


class TestHostsAndAgn:
    def test_saved_hosts_sorted_by_pcc(self, request_, found):
        saved = '[{"ID": "b", "PCC": 0.1, "Offset": 2, "RA": 0, "Dec": 0}, ' \
                '{"ID": "a", "PCC": 0.01, "Offset": 1, "RA": 0, "Dec": 0}]'
        with patch.object(A.TargetExtra.objects, "filter", side_effect=_te_filter({"Host Galaxies": saved})), \
                patch.object(A, "_catalog_class_names", return_value={}), \
                patch.object(A, "host_association") as ha:
            rows = A.get_host_galaxies(request_, "AT2025abc")
        assert [r["name"] for r in rows] == ["a", "b"]
        ha.assert_not_called()

    def test_no_saved_hosts_is_empty(self, request_, found):
        with patch.object(A.TargetExtra.objects, "filter", side_effect=_te_filter({})):
            assert A.get_host_galaxies(request_, "AT2025abc") == []

    def test_rerun_hosts_does_not_save(self, request_, found):
        df = pd.DataFrame([{"name": "a", "pcc": 0.01, "offset": 1.0, "ang_dist": 1 / 3600,
                            "ra": 0.0, "dec": 0.0, "catalog": "GLADE+", "z": float("nan")}])
        with patch.object(A, "host_association", return_value=df) as ha, \
                patch.object(A, "_catalog_class_names", return_value={"GLADE+": "GladePlus"}):
            row, = A.get_host_galaxies(request_, "AT2025abc", saved=False)
        assert ha.call_args.kwargs["save"] is False
        assert ha.call_args.kwargs["galaxy_catalogs"][0] is A.UserGalaxy
        assert row["catalog"] == "GladePlus" and row["z"] is None

    def test_rerun_agn_does_not_save_and_sorts_by_offset(self, request_, found):
        df = pd.DataFrame([{"name": "far", "ra": 0.0, "dec": 2 / 3600, "catalog": "Milliquas"},
                           {"name": "near", "ra": 0.0, "dec": 1 / 3600, "catalog": "Milliquas"}])
        with patch.object(A, "agn_association_2d", return_value=df) as agn, \
                patch.object(A, "_catalog_class_names", return_value={}):
            rows = A.get_associated_agn(request_, "AT2025abc", saved=False)
        assert agn.call_args.kwargs["save"] is False
        assert [r["name"] for r in rows] == ["near", "far"]

    def test_rerun_agn_no_matches(self, request_, found):
        with patch.object(A, "agn_association_2d", return_value=pd.DataFrame({})):
            assert A.get_associated_agn(request_, "AT2025abc", saved=False) == []


class TestPhotometry:
    def _qs(self, rows):
        qs = MagicMock()
        qs.order_by.return_value = qs
        qs.filter.return_value = qs
        qs.values_list.return_value = rows
        return qs

    def test_upload_format(self, request_, found):
        rows = [
            (datetime(2025, 1, 1, tzinfo=timezone.utc), "ZTF DR24", "ZTF", "g", 19.5, 0.1, None),
            (datetime(2025, 1, 2, tzinfo=timezone.utc), "", "", "r", None, None, 20.5),
        ]
        with patch.object(A.PhotometryReducedDatum.objects, "filter", return_value=self._qs(rows)):
            det, lim = A.get_photometry(request_, "AT2025abc")
        assert det == {"jd": pytest.approx(2460676.5), "telescope": "ZTF DR24", "filter": "g",
                       "magnitude": 19.5, "error": 0.1, "limit": None}
        assert lim["telescope"] is None and lim["magnitude"] is None and lim["limit"] == 20.5

    def test_filters(self, request_, found):
        qs = self._qs([])
        with patch.object(A.PhotometryReducedDatum.objects, "filter", return_value=qs):
            assert A.get_photometry(request_, "AT2025abc", filter="g, r", telescope="ztf",
                                    min_mjd=60000, max_mjd=60001) == []
        kwargs = [c.kwargs for c in qs.filter.call_args_list]
        assert {"bandpass__in": ["g", "r"]} in kwargs
        assert kwargs[-2]["timestamp__gte"] == datetime(2023, 2, 25, tzinfo=timezone.utc)
        assert kwargs[-1]["timestamp__lte"] == datetime(2023, 2, 26, tzinfo=timezone.utc)
        telescope_q = qs.filter.call_args_list[1].args[0]
        assert "source_name__icontains" in str(telescope_q) and "'ztf'" in str(telescope_q)


class TestScoresAndMetrics:
    def test_lc_metrics(self, request_, found):
        with patch.object(A, "cached_basic_light_curve_metrics", return_value=None) as m:
            assert A.get_light_curve_metrics(request_, "AT2025abc") is None
        m.assert_called_once_with(found)

    def test_ps_score_zero_reruns_association(self, request_, found):
        model = A.PS_CATALOGS[0].catalog_model.__name__
        with patch.object(A.TargetExtra.objects, "filter", side_effect=_te_filter({"ps_score": "0"})), \
                patch.object(A, "point_source_association",
                             return_value={model: ([12, 34], [2 / 3600, 1 / 3600])}) as psa:
            res = A.get_point_source_score(request_, "AT2025abc")
        psa.assert_called_once_with(found.id)
        assert res["ps_score"] == 0
        assert [m["name"] for m in res["matches"]] == ["34", "12"]
        assert res["matches"][0]["catalog"] == A.PS_CATALOGS[0].__name__
        assert res["matches"][0]["offset"] == pytest.approx(1.0)

    @pytest.mark.parametrize("value,expected", [("1", 1), (None, None)])
    def test_ps_score_no_match_or_unvetted(self, request_, found, value, expected):
        with patch.object(A.TargetExtra.objects, "filter", side_effect=_te_filter({"ps_score": value})), \
                patch.object(A, "point_source_association") as psa:
            assert A.get_point_source_score(request_, "AT2025abc") == {"ps_score": expected, "matches": []}
        psa.assert_not_called()

    @pytest.mark.parametrize("saved,expected", [
        ({}, None),
        ({"mpc_match_name": "None"}, {"name": None, "separation": None, "date": None}),
        ({"mpc_match_name": "(433) Eros", "mpc_match_sep": "2.5", "mpc_match_date": "2025-01-01"},
         {"name": "(433) Eros", "separation": 2.5, "date": "2025-01-01"}),
    ])
    def test_mpc_match(self, request_, found, saved, expected):
        qs = MagicMock()
        qs.values_list.return_value = list(saved.items())
        with patch.object(A.TargetExtra.objects, "filter", return_value=qs):
            assert A.get_mpc_match(request_, "AT2025abc") == expected


class TestComments:
    def test_get_comments(self, request_, found):
        comment = SimpleNamespace(id=1, user_name="me", user=None, comment="hi",
                                  submit_date=datetime(2025, 1, 1, tzinfo=timezone.utc))
        model = MagicMock()
        model.objects.filter.return_value.select_related.return_value.order_by.return_value = [comment]
        with patch.object(A.django_comments, "get_model", return_value=model), \
                patch.object(A.ContentType.objects, "get_for_model"):
            res = A.get_comments(request_, "AT2025abc")
        assert res == [{"id": 1, "user": "me", "comment": "hi", "submit_date": comment.submit_date}]
        kwargs = model.objects.filter.call_args.kwargs
        assert kwargs["object_pk"] == "7" and kwargs["is_public"] and not kwargs["is_removed"]

    def test_post_comment(self, request_, found):
        model = MagicMock()
        model.objects.create.side_effect = lambda **kw: SimpleNamespace(id=5, **kw)
        with patch.object(A.django_comments, "get_model", return_value=model), \
                patch.object(A.ContentType.objects, "get_for_model"), \
                patch.object(A.comment_was_posted, "send") as send:
            status, res = A.post_comment(request_, "AT2025abc", A.CommentSchema(comment="  nice SN  "))
        assert status == 201
        assert res["id"] == 5 and res["user"] == "me" and res["comment"] == "nice SN"
        created = model.objects.create.call_args.kwargs
        assert created["user"] is request_.auth and created["object_pk"] == "7"
        send.assert_called_once()
        assert send.call_args.kwargs["request"] is request_

    @pytest.mark.parametrize("text", ["   ", "x" * (A.COMMENT_MAX_LENGTH + 1)])
    def test_post_comment_rejects_empty_or_long(self, request_, found, text):
        with patch.object(A.django_comments, "get_model") as get_model:
            with pytest.raises(HttpError) as e:
                A.post_comment(request_, "AT2025abc", A.CommentSchema(comment=text))
        assert e.value.status_code == 400
        get_model.return_value.objects.create.assert_not_called()
