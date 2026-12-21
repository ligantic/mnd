from django.utils.translation import gettext_lazy as _
from rdrf.forms.navigation.quick_links import (
    QuickLinks,
    RegularMenuConfig,
    make_entries,
    make_link,
)

MIMSProductCache = make_link(
    "admin:mnd_mimsproductcache_changelist", _("MIMS Product cache")
)
MIMSCMICache = make_link(
    "admin:mnd_mimscmicache_changelist", _("MIMS CMI cache")
)
InProgressSignups = make_link(
    "mnd_in_progress_signups", _("In-progress signups")
)


class MNDRegularMenuConfig(RegularMenuConfig):
    def admin_page_links(self):
        ret_val = super().admin_page_links()
        ret_val.update(
            make_entries(MIMSProductCache, MIMSCMICache, InProgressSignups)
        )
        return ret_val


class MNDQuickLinks(QuickLinks):
    REGULAR_MENU_CONFIG = MNDRegularMenuConfig
