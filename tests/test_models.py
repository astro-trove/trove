"""
Unit tests for Django models and model methods.

These test the models in trove_targets/models.py and candidate_vetting/models.py.
"""
import numpy as np


class TestTargetModel:
    """Tests for Target model in trove_targets/models.py"""

    def test_healpix_calculation(self):
        """Test HEALPix index calculation from coordinates."""
        import astropy_healpix as ah
        from astropy import units as u
        
        ra = 150.0 * u.deg
        dec = 30.0 * u.deg
        nside = 1024
        
        healpix = ah.lonlat_to_healpix(ra, dec, nside, order='nested')
        
        assert isinstance(healpix, (int, np.integer))
        assert healpix >= 0


class TestTargetDistanceFromRedshift:
    """Target.save recomputes distance (Mpc) whenever a redshift is set."""

    def test_distance_from_redshift_uses_trove_cosmology(self):
        from django.conf import settings
        from trove_targets.models import distance_from_redshift

        expected = settings.COSMO.luminosity_distance(0.01).value
        assert distance_from_redshift(0.01) == expected

    def test_distance_from_redshift_without_positive_redshift(self):
        from trove_targets.models import distance_from_redshift

        assert distance_from_redshift(None) is None
        assert distance_from_redshift(0) is None
        assert distance_from_redshift(-0.1) is None

    def _save(self, target):
        from unittest.mock import patch
        from tom_targets.models import BaseTarget

        with patch.object(BaseTarget, "save"):
            target.save()

    def test_save_sets_distance_from_redshift(self):
        from django.conf import settings
        from trove_targets.models import Target

        target = Target(name="AT2025abc", ra=150.0, dec=30.0, mwebv=0.1, redshift=0.05, distance=1.0)
        self._save(target)
        assert target.distance == settings.COSMO.luminosity_distance(0.05).value

    def test_save_keeps_distance_without_redshift(self):
        from trove_targets.models import Target

        target = Target(name="AT2025abc", ra=150.0, dec=30.0, mwebv=0.1, redshift=None, distance=42.0)
        self._save(target)
        assert target.distance == 42.0
