from kivy.metrics import dp
from kivy.properties import NumericProperty
from kivymd.uix.gridlayout import MDGridLayout


class AdaptiveCardGrid(MDGridLayout):
    """Grid that sizes itself to N capped cards and recenters in the parent."""

    max_card_width = NumericProperty(dp(360))
    max_cols = NumericProperty(3)

    def on_parent(self, instance, parent):
        # Must watch the parent: size_hint_x is None, so our own width is
        # assigned here and cannot be the resize signal (that would cycle).
        if parent:
            parent.bind(width=self._reflow)
            self._reflow()

    def _reflow(self, *_args):
        parent = self.parent
        if not parent:
            return
        spacing = self.spacing[0]
        avail = parent.width
        cols = min(
            max(len(self.children), 1),
            int(self.max_cols),
            max(1, int((avail + spacing) // (self.max_card_width + spacing))),
        )
        self.cols = cols
        self.width = min(avail, cols * self.max_card_width + (cols - 1) * spacing)
