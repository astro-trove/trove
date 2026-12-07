from django.db import migrations


class Migration(migrations.Migration):
    """Drop the legacy candidate_vetting_scorefactor table (issue #407).

    ScoreFactor moved from the candidate_vetting app to scoring, but the old model was
    removed from candidate_vetting without a migration that drops its table. Deployed
    databases still have it, with a foreign key to tom_nonlocalizedevents_eventcandidate
    that Django no longer knows about, so deleting an EventCandidate that has legacy rows
    fails at commit with an IntegrityError. The current score factors live in
    scoring_scorefactor.
    """

    dependencies = [
        ("scoring", "0002_catalogwritecounters_usergalaxyq3c_and_more"),
    ]

    operations = [
        migrations.RunSQL(
            "DROP TABLE IF EXISTS candidate_vetting_scorefactor;",
            reverse_sql=migrations.RunSQL.noop,
        ),
    ]
