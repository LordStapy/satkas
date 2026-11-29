import asyncio
import os

from kivy.animation import Animation
from kivy.app import App
from kivy.lang import Builder
from kivy.properties import (
    AliasProperty, BooleanProperty, ColorProperty, ObjectProperty, StringProperty,
)
from kivymd.uix.boxlayout import MDBoxLayout

from satkas.ui.common import AdaptiveCardGrid, SurfaceCard  # AdaptiveCardGrid used by the kv
from satkas.ui.screens.base_responsive_layout import (
    BaseResponsiveLayout,
    DesktopLayout,
    TabletLayout,
    MobileLayout
)


_SERVICE_KEYS = (
    "tor_service",
    "kaspad_service",
    "kaspa_wallet_service",
    "ln_wallet_service",
    "bitcoin_service",
    "btc_wallet_service",
)

ICON_STYLES = {
    "tor": (0.49, 0.27, 0.60, 1),
    "kaspa": (0.29, 0.92, 0.80, 1),
    "bitcoin": (0.97, 0.58, 0.10, 1),
    "lightning": (1.00, 0.69, 0.13, 1),
    "lnbits": (0.94, 0.07, 0.75, 1),
}

_DOT_IDLE = (0.55, 0.55, 0.55, 1)
_DOT_ERROR = (0.8, 0, 0, 1)
_DOT_OK_DIM = (0.18, 0.62, 0.28, 1)
_DOT_OK_BRIGHT = (0.22, 1.0, 0.32, 1)
_PULSE_S = 1.5


class Dashboard(MDBoxLayout):
    tor_service = ObjectProperty(None)
    kaspad_service = ObjectProperty(None)
    kaspa_wallet_service = ObjectProperty(None)
    ln_wallet_service = ObjectProperty(None)
    bitcoin_service = ObjectProperty(None)
    btc_wallet_service = ObjectProperty(None)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._sm = App.get_running_app().service_manager
        self._sm.register_observer(self._on_services_changed)
        self._pull_services()

    def _on_services_changed(self, changed):
        self._pull_services(changed)

    def _pull_services(self, keys=None):
        for key in keys or _SERVICE_KEYS:
            setattr(self, key, getattr(self._sm, key))


Builder.load_file(os.path.join(os.path.dirname(__file__), 'dashboard_screen.kv'))


class DashboardScreenDesktop(DesktopLayout):
    pass


class DashboardScreenTablet(TabletLayout):
    pass


class DashboardScreenMobile(MobileLayout):
    pass


class ServiceCard(SurfaceCard):
    service = ObjectProperty(None, allownone=True)

    service_name = StringProperty('')
    service_status_string = StringProperty('')
    service_is_enabled = BooleanProperty(False)
    service_is_detected = BooleanProperty(False)
    service_can_refresh = BooleanProperty(False)
    service_icon = StringProperty('help-circle-outline')
    service_icon_color = ColorProperty((1, 1, 1, 1))
    status_dot_icon = AliasProperty(
        lambda self: 'circle' if self.service_is_enabled else 'circle-outline',
        bind=['service_is_enabled'],
        cache=False,
    )
    status_dot_display_color = ColorProperty(_DOT_IDLE)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._watched = None
        self._status_pulse_anim = None

    def on_service(self, *args):
        if self._watched is not None:
            self._watched.unregister_observer(self._on_service_changed)
        self._watched = self.service
        if self.service is not None:
            self.service.register_observer(self._on_service_changed)
            self.apply_status(self.service.as_dict())

    def _on_service_changed(self, _fields):
        self.apply_status(self.service.as_dict())

    def apply_status(self, values):
        """Set the card from a service's as_dict()."""
        self.service_name = values['service_name']
        self.service_status_string = values['service_status_string']
        self.service_is_enabled = bool(values['is_enabled'])
        self.service_is_detected = bool(values['is_detected'])
        self.service_can_refresh = bool(values['can_refresh'])
        self.service_icon = values['service_icon']
        self.service_icon_color = ICON_STYLES.get(values['icon_style'], (1, 1, 1, 1))

    def on_service_name(self, *args):
        self._sync_status_pulse()

    def on_service_is_enabled(self, *args):
        self._sync_status_pulse()

    def on_service_is_detected(self, *args):
        self._sync_status_pulse()

    def _stop_status_pulse(self):
        if self._status_pulse_anim is not None:
            self._status_pulse_anim.cancel(self)
            self._status_pulse_anim = None

    def _sync_status_pulse(self, *args):
        self._stop_status_pulse()
        if "External" in self.service_name:
            self.status_dot_display_color = _DOT_IDLE
        elif self.service_is_enabled and self.service_is_detected:
            self.status_dot_display_color = _DOT_OK_DIM
            anim = (
                Animation(
                    status_dot_display_color=_DOT_OK_BRIGHT,
                    duration=_PULSE_S,
                    t="in_out_sine",
                )
                + Animation(
                    status_dot_display_color=_DOT_OK_DIM,
                    duration=_PULSE_S,
                    t="in_out_sine",
                )
            )
            anim.repeat = True
            self._status_pulse_anim = anim
            anim.start(self)
        elif self.service_is_enabled:
            self.status_dot_display_color = _DOT_ERROR
        else:
            self.status_dot_display_color = _DOT_IDLE

    def refresh_service(self, *args):
        asyncio.create_task(self.service.update_status(run_once=True))


class DashboardScreen(BaseResponsiveLayout):

    def __init__(self, **kwargs):
        super().__init__(**kwargs)

        self.app = App.get_running_app()

        self.mobile_view = DashboardScreenMobile()
        self.tablet_view = DashboardScreenTablet()
        self.desktop_view = DashboardScreenDesktop()


        self.active_task = None

    def on_enter(self):
        self.app.root.get_screen('main_screen').children[0].ids.top_bar_title.text = "Dashboard"

    def on_leave(self):
        if self.active_task:
            self.active_task.cancel()
            self.active_task = None
