from trove_targets.models import Target
from tom_nonlocalizedevents.models import NonLocalizedEvent
from tom_common.htmx_table import HTMXTable
import django_tables2 as tables
from django.utils.html import format_html

class _EventIDListColumn(tables.Column):
    def render(self, value):
        if not value:
            return ""
        
        # Split by newline and create links for each
        event_ids = value.strip().split('\n')
        links = []
        
        for event_id in event_ids:
            nle = NonLocalizedEvent.objects.get(event_id=event_id)
            url = f"/eventcandidates/?nonlocalizedevent={nle.id}"  # or use reverse()
            link = format_html(
                '<a href="{}" target="_blank">{}</a>',
                url,
                event_id
            )
            links.append(link)
        
        # Join links with <br>
        return format_html('<br>'.join(str(link) for link in links))

class TroveTargetTable(HTMXTable):
    
    name = tables.Column(
        linkify=True,
        attrs={"a": {"hx-boost": "false"}}
    )

    _ra = tables.Column(verbose_name="RA")
    _dec = tables.Column(verbose_name="Dec")
    _z = tables.Column(verbose_name="Redshift z")
    first_detection = tables.Column(verbose_name="First Detection")
    associated_events = _EventIDListColumn(verbose_name="Associated Events")

    def __init__(self, *args, visible_columns=None, **kwargs):
        # tom_base's TargetListView passes visible_columns for its column picker;
        # Trove uses a fixed column set, so ignore it.
        super().__init__(*args, **kwargs)

    def render_first_detection(self, value):
        if value is None:
            return "—"
        return value.strftime("%Y-%m-%d %H:%M:%S %Z")

    class Meta(HTMXTable.Meta):
        model = Target # the model to pull the table info from
        fields = ['name', '_ra', '_dec', 'first_detection', '_z', 'associated_events'] # the columns in the table
        exclude = ["selection"]
        template_name = "django_tables2/bootstrap5.html"
        partial_template_name = "trove_targets/partials/target_table_partial.html"
        
