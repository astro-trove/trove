"""Tests for the Einstein Probe alert stream handler (issue #409)."""
from unittest.mock import MagicMock, patch

from django.test import override_settings

from trove_nonlocalizedevents import alertstream_handlers

_MOD = "trove_nonlocalizedevents.alertstream_handlers"

# Sample EP WXT alert, in the shape the gcn.notices.einstein_probe.wxt.alert topic sends
EP_WXT_ALERT = {
    "instrument": "WXT",
    "trigger_time": "2026-12-04T12:34:56.000Z",
    "id": ["EP261204a"],
    "ra": 150.123,
    "dec": -20.456,
    "ra_dec_error": 0.05,
    "image_energy_range": [0.5, 4],
    "net_count_rate": 0.4,
    "image_snr": 9.5,
    "additional_info": "",
}


@override_settings(
    NLE_LINKS=[("https://tom.example.org/nonlocalizedevents/{nle.event_id}/", "Example")],
    TARGET_LINKS=[("https://tom.example.org/targets/{target.name}/", "Example")],
)
@patch(f"{_MOD}.vet_or_post_error")
@patch(f"{_MOD}.EventCandidate")
@patch(f"{_MOD}.Target")
@patch(f"{_MOD}.calculate_credible_region")
@patch(f"{_MOD}.CredibleRegionContour")
@patch(f"{_MOD}.EventSequence")
@patch(f"{_MOD}.create_elliptical_localization")
@patch(f"{_MOD}.NonLocalizedEvent")
def test_handle_einstein_probe_alert_builds_alert_text(
    mock_nle, mock_create_loc, mock_seq, mock_crc, mock_calc, mock_target, mock_ec, mock_vet
):
    nle = MagicMock(event_id="EP261204a")
    nle.sequences.count.return_value = 0
    mock_nle.objects.get_or_create.return_value = (nle, True)
    mock_create_loc.return_value = (MagicMock(), None)
    mock_seq.objects.update_or_create.return_value = (MagicMock(), True)
    mock_crc.objects.filter.return_value.exists.return_value = True
    target = MagicMock()
    target.name = "EP261204a"
    mock_target.objects.create.return_value = target
    mock_ec.objects.get_or_create.return_value = (MagicMock(), True)

    with patch.object(alertstream_handlers.logger, "info") as mock_info:
        alertstream_handlers.handle_einstein_probe_alert(MagicMock(content=EP_WXT_ALERT), MagicMock())

    logged = [call.args[0] for call in mock_info.call_args_list]
    sent = [msg for msg in logged if msg.startswith("Sending EP alert")]
    assert len(sent) == 1
    assert "<https://tom.example.org/targets/EP261204a/|EP261204a>" in sent[0]
    assert "<https://tom.example.org/nonlocalizedevents/EP261204a/|Localization>" in sent[0]
    assert "Finished processing alert for EP261204a" in logged
    mock_vet.assert_called_once_with(target)
