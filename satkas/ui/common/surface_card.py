from kivy.properties import BooleanProperty
from kivy.uix.boxlayout import BoxLayout
from kivymd.uix.card import MDCard


class SurfaceCard(MDCard):
    """Card chrome. Grabs a touch only when interactive is True."""

    interactive = BooleanProperty(False)

    def on_touch_down(self, touch):
        if self.interactive:
            return super().on_touch_down(touch)
        return BoxLayout.on_touch_down(self, touch)
