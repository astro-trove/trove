import time

from django.core.management.base import BaseCommand
from django.db import connection
from trove_targets.models import Target, distance_from_redshift
from tom_targets.models import BaseTarget
from trove_targets.alertstream_handlers import vet_or_post_error
from datetime import datetime, timedelta
from candidate_vetting.models import TnsQ3C

import logging

from astropy.coordinates import SkyCoord
from healpix_alchemy.constants import HPX

logger = logging.getLogger(__name__)
new_format = logging.Formatter("[%(asctime)s] %(levelname)s : s%(message)s")
for handler in logger.handlers:
    handler.setFormatter(new_format)

def update_distances_from_redshift(target_ids):
    """Set distance from redshift for targets whose redshift was changed in raw SQL"""
    targets = list(Target.objects.filter(basetarget_ptr_id__in=target_ids, redshift__gt=0))
    for target in targets:
        target.distance = distance_from_redshift(target.redshift)
    Target.objects.bulk_update(targets, ["distance"])
    return len(targets)


class Command(BaseCommand):
    help = ("Updates, merges, and adds targets from the tns_q3c table (maintained outside the TOM Toolkit). \n"+
            "Example:\n\n"+
            "\t--lookback-days-nle 100 --first-det-min -1 --first-det-max 10 --vetting-lookback-start 150 --vetting-lookback-end 90 "+
            "will look for NLEs from the last 100 days, associate TNS "+
            "transients with first detection between 1 day pre- and 10 days "+
            "post-NLE, and vet everything between 150 and 90 days old with "+
            "respect to current time")
    

    def add_arguments(self, parser):
        parser.add_argument(
            "--lookback-days-nle",
            help="Consider nonlocalized events active if event at MOST "+
            "this many days ago. POSITIVE number expected.",
            type=float,
            default=7.0,
        )
        parser.add_argument(
            "--first-det-min",
            help="Associate TNS targets with first detection at EARLIEST "+
            "|first-det-min| days before nonlocalized event. NEGATIVE number "+
            "expected. Default -1, which will consider targets with first "+
            "detection at earliest 1 day before nonlocalized event.",
            type=float,
            default=-1,
        )
        parser.add_argument(
            "--first-det-max",
            help="Associate TNS targets with first detection at LATEST "+
            "first-det-max days after nonlocalized event. POSITIVE number "+
            "expected.",
            type=float,
            default=10,
        )
        parser.add_argument(
            "--vetting-lookback-start",
            help="Re-vet TNS targets with discovery date AFTER "+
            "(now - vetting-lookback-start) days ago. POSITIVE number "+
            "expected, e.g., 10 will re-vet targets less than 10 days old. "+
            "Default None, which will re-vet new TNS targets only.",
            type=float,
            default=None,
        )
        parser.add_argument(
            "--vetting-lookback-end",
            help="Re-vet TNS targets with discovery date EARLIER than "+
            "(now - vetting-lookback-end) days ago. POSITIVE number "+
            "expected, e.g., 5 will re-vet targets more than 5 days old. "+
            "Default 0, which will re-vet everything up to now if and only "+
            "if vetting-lookback-start also specified.",
            type=float,
            default=0,
        )

    def handle(
        self,
        lookback_days_nle=7.0,
        first_det_min=-1,
        first_det_max=10,
        vetting_lookback_start=None,
        vetting_lookback_end=None,
        **kwargs,
    ):

        with connection.cursor() as cursor:
            cursor.execute("""
                 --STEP 0: update coordinates and prefix of existing targets with TNS names
                 UPDATE tom_targets_basetarget AS tt
                 SET name = CONCAT(tns.name_prefix, tns.name),
                     ra = tns.ra,
                     dec = tns.declination,
                     modified = NOW()
                 FROM tns_q3c AS tns
                 WHERE (tt.name=CONCAT('AT', tns.name)
                        OR tt.name=CONCAT('SN', tns.name)
                        OR tt.name=CONCAT('TDE', tns.name)
                        OR tt.name=CONCAT('FRB', tns.name))
                   AND (q3c_dist(tt.ra, tt.dec, tns.ra, tns.declination) > 0
                        OR tt.name != CONCAT(tns.name_prefix, tns.name))
                   AND NOT EXISTS (
                        SELECT 1 FROM tom_targets_basetarget AS other
                        WHERE other.id != tt.id
                        AND other.name = CONCAT(tns.name_prefix, tns.name)
                   )
                 RETURNING tt.id;
             """)
            updated_ids = [row[0] for row in cursor.fetchall()]
            updated_targets_coords = Target.objects.filter(id__in=updated_ids)

        logger.info(
            f"Updated coordinates of {len(updated_targets_coords):d} targets to match the TNS."
        )

        logger.info(
            "Crossmatching TNS with targets table. This will take several minutes."
        )
        with connection.cursor() as cursor:
            cursor.execute(
                """
                --STEP 1: crossmatch TNS transients with existing targets and store in tns_matches table
                CREATE TEMPORARY TABLE tns_matches AS
                SELECT target.id, target.name, t.tns_name, t.sep, t.ra, t.dec
                FROM tom_targets_basetarget AS target LEFT JOIN LATERAL (
                    SELECT CONCAT(tns.name_prefix, tns.name) AS tns_name,
                        q3c_dist(target.ra, target.dec, tns.ra, tns.declination) AS sep,
                        tns.ra,
                        tns.declination as dec
                    FROM tns_q3c AS tns
                    WHERE q3c_join(target.ra, target.dec, tns.ra, tns.declination, 2. / 3600) AND name_prefix != 'FRB'
                    ORDER BY sep, discoverydate, tns.name LIMIT 1 -- if there are duplicates in the TNS, use the earlier one
                ) AS t ON true
                WHERE t.tns_name IS NOT NULL;
                
                -- the top_tns_matches table tells you the target names and coordinates we are going to adopt
                CREATE TEMPORARY TABLE top_tns_matches AS
                SELECT DISTINCT ON (tns_name) *
                FROM tns_matches
                ORDER BY tns_name, name=tns_name desc, sep; -- prefer the one that already has the TNS name, if any
                
                -- after this, the tns_matches table tells you which targets need to be merged and deleted
                DELETE FROM tns_matches
                WHERE name IN (
                    SELECT name from top_tns_matches
                );
                """
            )

        with connection.cursor() as cursor:
            cursor.execute(
                """
                --STEP 2: update existing non-TNS targets within 2" of a TNS transient to have the TNS name and coordinates
                UPDATE tom_targets_basetarget AS tt
                SET name=tm.tns_name, ra=tm.ra, dec=tm.dec, modified=NOW()
                FROM top_tns_matches AS tm
                WHERE tt.name=tm.name AND (tm.name != tm.tns_name OR sep > 0)
                RETURNING tt.id;
                """
            )
            updated_ids = [row[0] for row in cursor.fetchall()]
            updated_targets = Target.objects.filter(id__in=updated_ids)

        logger.info(f"Updated {len(updated_targets):d} targets to match the TNS.")

        with connection.cursor() as cursor:
            cursor.execute(
                """
                --STEP 2.5: save the old target name as an alias, unless it is a temporary "J" name
                INSERT INTO tom_targets_targetname (name, created, target_id, modified)
                SELECT tm.name, NOW(), tm.id, NOW()
                FROM top_tns_matches AS tm
                WHERE tm.name != tm.tns_name AND LEFT(tm.name, 1) != 'J'
                ON CONFLICT (name) DO NOTHING;

                --STEP 3: merge any other matches into the new target
                CREATE TEMPORARY TABLE targets_to_merge AS
                SELECT tm.id AS old_id, ttm.id AS new_id, tm.name AS old_name, ttm.name AS new_name
                FROM tns_matches as tm
                JOIN top_tns_matches AS ttm ON ttm.name=tm.tns_name;
                
                UPDATE candidates
                SET targetid=new_id
                FROM targets_to_merge
                WHERE targetid=old_id;
                
                UPDATE tom_dataproducts_dataproduct
                SET target_id=new_id
                FROM targets_to_merge
                WHERE target_id=old_id;
                
                UPDATE tom_dataproducts_reduceddatum
                SET target_id=new_id
                FROM targets_to_merge
                WHERE target_id=old_id;

                -- skip points the new target already has, which would violate the
                -- unique constraints (they get deleted along with the old target)
                UPDATE tom_dataproducts_photometryreduceddatum AS p
                SET target_id=new_id
                FROM targets_to_merge
                WHERE p.target_id=old_id
                AND NOT EXISTS (
                    SELECT 1 FROM tom_dataproducts_photometryreduceddatum AS q
                    WHERE q.target_id=new_id
                    AND q.bandpass=p.bandpass
                    AND q.timestamp=p.timestamp
                    AND q.instrument=p.instrument
                    AND q.reduction_version=p.reduction_version
                    AND (q.brightness=p.brightness OR q."limit"=p."limit")
                );

                UPDATE tom_nonlocalizedevents_eventcandidate
                SET target_id=new_id
                FROM targets_to_merge
                WHERE target_id=old_id;
                
                UPDATE tom_observations_observationrecord
                SET target_id=new_id
                FROM targets_to_merge
                WHERE target_id=old_id;
                
                UPDATE tom_targets_targetextra
                SET target_id=new_id
                FROM targets_to_merge
                WHERE target_id=old_id
                AND NOT EXISTS (
                    SELECT 1 FROM tom_targets_targetextra
                    WHERE target_id=new_id AND key=key
                );

                DELETE FROM tom_targets_targetextra
                WHERE target_id IN (SELECT old_id FROM targets_to_merge);
                
                UPDATE tom_targets_targetlist_targets
                SET basetarget_id=new_id
                FROM targets_to_merge
                WHERE basetarget_id=old_id;
                
                UPDATE tom_targets_targetname
                SET target_id=new_id
                FROM targets_to_merge
                WHERE target_id=old_id;
                """
            )

        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT old_id FROM targets_to_merge
                """
            )
            ids_to_delete = [row[0] for row in cursor.fetchall()]

        deleted_targets = Target.objects.filter(id__in=ids_to_delete)
        deleted_targets.delete()

        with connection.cursor() as cursor:
            cursor.execute(
                """
                --STEP 3.5: save the old target name as an alias, unless it is a temporary "J" name
                INSERT INTO tom_targets_targetname (name, created, target_id, modified)
                SELECT old_name, NOW(), new_id, NOW()
                FROM targets_to_merge AS tm
                WHERE LEFT(old_name, 1) != 'J'
                ON CONFLICT (name) DO NOTHING;
                """
            )
        logger.info(f"Merged {len(deleted_targets):d} targets into TNS targets.")
        for target in deleted_targets:
            logger.info(f" - deleted target {target.name} during merge")

        with connection.cursor() as cursor:
            cursor.execute(
                """
                --STEP 4: add all other unmatched TNS transients to the targets table (removing duplicate names)
                INSERT INTO tom_targets_basetarget (name, type, created, modified, permissions, ra, dec, epoch, scheme, shared_by, shared_from)
                SELECT CONCAT(tns.name_prefix, tns.name), 'SIDEREAL', NOW(), NOW(), 'PUBLIC', tns.ra, tns.declination, 2000, '', '', ''
                FROM tns_q3c AS tns
                WHERE tns.name_prefix != 'FRB'
                      AND tns.name != '2023hzc' AND tns.name != '2026pmf' -- skip duplicates in the TNS: AT2016jlf, AT2026pme
                      -- skip existing names up front: ON CONFLICT alone still consumes a sequence value per row
                      AND NOT EXISTS (
                          SELECT 1 FROM tom_targets_basetarget AS bt
                          WHERE bt.name = CONCAT(tns.name_prefix, tns.name)
                      )
                ON CONFLICT (name) DO NOTHING
                RETURNING id;
                """
            )

            new_target_ids = [row[0] for row in cursor.fetchall()]
            new_targets = Target.objects.filter(id__in=new_target_ids)

        logger.info(f"Added {len(new_targets):d} new targets from the TNS.")

        # update the Trove Target table with redshift and classification info from TNS
        with connection.cursor() as cursor:
            cursor.execute(
                """
                -- Step 5: Update the trove_targets_target table with redshift and classifications from TNS
                -- TNS wins when it has a value, but a missing TNS value never erases one
                -- that TROVE already has (e.g., from Astro-COLIBRI or entered by a user)
                WITH mismatched_targets AS (
                  SELECT DISTINCT tt.basetarget_ptr_id, tns.redshift, NULLIF(tns.objtype, '') AS objtype
                  FROM trove_targets_target AS tt
                  INNER JOIN tom_targets_basetarget AS bt
                    ON bt.id = tt.basetarget_ptr_id
                  INNER JOIN tns_q3c AS tns
                    ON tns.name = REGEXP_REPLACE(bt.name, '^[^0-9]*', '')
                  WHERE (tns.redshift IS NOT NULL
                         AND tt.redshift IS DISTINCT FROM tns.redshift)
                    OR (NULLIF(tns.objtype, '') IS NOT NULL
                         AND tt.classification IS DISTINCT FROM tns.objtype)
                )
                UPDATE trove_targets_target AS tt
                SET redshift = COALESCE(mt.redshift, tt.redshift),
                    classification = COALESCE(mt.objtype, tt.classification)
                FROM mismatched_targets AS mt
                WHERE tt.basetarget_ptr_id = mt.basetarget_ptr_id
                RETURNING tt.basetarget_ptr_id;
                """
            )

            updated_target_ids = [row[0] for row in cursor.fetchall()]
        logger.info(
            f"Updated {len(updated_target_ids):d} targets with classifications and/or redshifts from the TNS."
        )
        # the raw SQL above skips Target.save, so recompute the distances here
        update_distances_from_redshift(updated_target_ids)

        # Finally, we need to insert these into the Trove Target table rather than
        # just the TOM BaseTarget table

        # these missing_targets should be the ones that are added to the BaseTarget
        # table but not the Trove Targets table
        # note that we will recompute the healpix, etc. below. These are just
        # temporary placeholders
        missing_targets = BaseTarget.objects.filter(target__isnull=True)
        missing_target_ids = [t.id for t in missing_targets]
        logger.info(
            f"Adding {len(missing_targets):d} from basetarget table to trove target table"
        )
        for basetarget in missing_targets:
            # create the target with the basetarget ptr
            coord = SkyCoord(basetarget.ra, basetarget.dec, unit="deg")
            with connection.cursor() as cursor:
                cursor.execute(f"""
                INSERT INTO trove_targets_target (
                    basetarget_ptr_id,
                    healpix
                )
                VALUES (
                    {basetarget.id},
                    {HPX.skycoord_to_healpix(coord)}
                )
                """)

        # now we need to vet all targets in user provided range
        new_or_updated = list(
            # the set here just takes the unique set of these lists to make sure we
            # don't vet more than necessary
            set(updated_target_ids + new_target_ids + missing_target_ids)
        )
        if vetting_lookback_start is not None:
            recent_tns_transients = TnsQ3C.objects.filter(
                discoverydate__gte = datetime.now() - timedelta(days=vetting_lookback_start),
                discoverydate__lte = datetime.now() - timedelta(days=vetting_lookback_end)
            )
            tns_names = [q.name_prefix + q.name for q in list(recent_tns_transients)]
            targets_to_vet = Target.objects.filter(name__in=tns_names)
        else:
            targets_to_vet = Target.objects.filter(basetarget_ptr_id__in=new_or_updated)

        nvet = targets_to_vet.count()
        logger.info(f"Vetting {nvet} targets from TNS, this might take a bit...")
        vetting_start = time.time()
        for ii, trove_target in enumerate(targets_to_vet):
            single_vetting_start = time.time()
            vet_or_post_error(
                trove_target,
                # slack_tns,
                # channel='alerts-tns',
                lookback_days_nle=lookback_days_nle,
                first_det_min=first_det_min,
                first_det_max=first_det_max,
                use_async_mpc=True,
            )
            single_vetting_time = time.time() - single_vetting_start
            logger.info("##########################################################")
            logger.info(
                f"[{ii + 1}/{nvet}] Vetting {trove_target.name} took {single_vetting_time:.2f}s. "
                + f"So far, vetting of TNS transients has taken {(time.time() - vetting_start) / 60:.2f}mins"
            )
            logger.info("##########################################################")

        if nvet: 
            total_vetting_time = time.time() - vetting_start
            logger.info(
                f"Vetting took {total_vetting_time / 60:.2f}mins with an average of "
                + f"{total_vetting_time / nvet:.2f}s per target"
            )
