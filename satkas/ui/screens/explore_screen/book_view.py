import asyncio
import os
from math import ceil

from kivy.animation import Animation
from kivy.app import App
from kivy.clock import Clock
from kivy.lang import Builder
from kivy.metrics import dp, sp
from kivy.properties import BooleanProperty, NumericProperty
from kivy.uix.behaviors import ButtonBehavior
# Imported so the kv rules resolve. Kivy registers these on import.
from kivymd.uix.boxlayout import MDBoxLayout
from kivymd.uix.divider import MDDivider
from kivymd.uix.label import MDIcon, MDLabel
from kivymd.uix.widget import MDWidget

from satkas.core.db.models import P2PNode, Setting


# RobotoMono at Body/medium is ~9dp. But font scaling is not perfect and varies between devices.
#_CH = dp(9)
_CH = ceil(sp(14) * 1229 / 2048) # <- this should work better and adapt to various screens.
# Ideally, we should always account for 1 extra char than what we actually need.
_AMOUNT_GAP = dp(12)
_AMOUNT_MIN = _CH * 6 + _AMOUNT_GAP + _CH * 6
_OUTER_MIN = _CH * 9
# ###.## so the header and the digits share one edge. Alignment does the rest.
_PRICE_W = _CH * 6
# 4dp, a 16sp icon, 4dp. The slot stays when the icon is absent.
_ICON = sp(16)
_GAP = dp(24)
# Gap between the icon and the price. The elastic gaps sit around the amounts.
_FIXED_GAP = dp(4)
_SPACER_MIN = dp(8)
# 8dp on each side.
_ROW_PAD = dp(8)
_ROW_H = dp(32)
_HEADER_H = dp(64)
_DIV_H = dp(1)
# Padding, gutter, fixed gap, price, elastic gap, amounts, elastic gap, peer slot.
_COL_MIN = (
    _ROW_PAD + _GAP + _FIXED_GAP + _PRICE_W + _SPACER_MIN
    + _AMOUNT_MIN + _SPACER_MIN + _OUTER_MIN
)
# No peer slot, so no second elastic gap.
_COMPACT_COL_MIN = _ROW_PAD + _GAP + _FIXED_GAP + _PRICE_W + _SPACER_MIN + _AMOUNT_MIN
_BID = (0.30, 0.75, 0.40, 0.14)
_ASK = (0.85, 0.25, 0.22, 0.14)
# Same key as the old book. True means the user stacked it.
_BOOK_STACK = 'explore.book_stack'
_BID_TYPES = ('kas2sat', 'kas2btc')
_ASK_TYPES = ('sat2kas', 'btc2kas')
_RAIL_ICON = {
    'kas2sat': 'lightning-bolt-outline',
    'sat2kas': 'lightning-bolt-outline',
    'kas2btc': 'link-variant',
    'btc2kas': 'link-variant',
}


def format_price(value, quoted=False, mirror=False, offer=False):
    # Three trailing spaces on a level match the ".00" of a quote,
    # so a right-aligned bid integer stays put.
    if quoted:
        return f"{' ' if not mirror else ''}{value:.2f}"
    if offer:
        return f"{' ' if not mirror else ''}{value}"
    return f"{'  ' if mirror else ' '}{value}   "


def rail_icon(swap_type):
    return _RAIL_ICON.get(swap_type, '')


def _band_color(color):
    red, green, blue, _alpha = color
    return (min(red + 0.35, 1), min(green + 0.35, 1), min(blue + 0.35, 1), 0.08)


def _peer_label(pubkey):
    row = P2PNode.get_or_none(P2PNode.pubkey == pubkey)
    if row is not None and row.alias:
        return row.alias
    return pubkey[:8]


class BookEntry:
    def __init__(self, price, max_amount, min_amount, outer='', icon='', quoted=False, on_release=None):
        self.price = price
        self.max_amount = max_amount
        self.min_amount = min_amount
        self.outer = outer
        self.icon = icon
        self.quoted = quoted
        self.on_release = on_release


def _cell(text, width=None, halign='left', text_color=None, shorten=False):
    if text_color is None:
        text_color = App.get_running_app().theme_cls.onSurfaceColor
    label = MDLabel(
        text=str(text),
        size_hint_x=None if width is not None else 1,
        theme_font_name='Custom',
        font_name='RobotoMono',
        font_style='Body',
        role='medium',
        halign=halign,
        valign='middle',
        theme_text_color='Custom',
        text_color=text_color,
        shorten=shorten,
    )
    # KivyMD fades text_color in from the default white. Rebuilt rows would flash.
    Animation.cancel_all(label, 'color')
    label.color = text_color
    if width is not None:
        label.width = width
    label.bind(size=lambda widget, *_args: setattr(widget, 'text_size', widget.size))
    return label


class BookRow(ButtonBehavior, MDBoxLayout):
    # Children are added once, in their final order. KivyMD's remove_widget
    # walks every theme observer, so the row is never reordered afterwards.
    def __init__(
        self, mirror=False, header=False, price='', max_text='', min_text='',
        outer=None, icon='', wash=None, price_color=None,
        row_height=_ROW_H, gutter_width=_GAP, **kwargs,
    ):
        super().__init__(**kwargs)
        self.height = row_height
        if wash is not None:
            # KivyMD fades md_bg_color in from the drawn _md_bg_color. Setting the
            # drawn color first makes that fade a no-op, so rebuilt rows do not flash.
            self._md_bg_color = wash
            self.md_bg_color = wash
        theme = App.get_running_app().theme_cls
        gutter = MDBoxLayout(
            size_hint_x=None, width=gutter_width, padding=((_GAP - _ICON) / 2, 0),
        )
        if icon:
            gutter.add_widget(MDIcon(
                icon=icon,
                #size_hint=(None, None),
                theme_font_size='Custom',
                font_size=_ICON,
                pos_hint={'center_y': 0.5},
            ))
        # Max stays on the left of min, on both columns.
        amounts = MDBoxLayout(
            orientation='horizontal', size_hint_x=None, width=_AMOUNT_MIN, spacing=_AMOUNT_GAP,
        )
        amounts.add_widget(_cell(max_text, halign='right'))
        amounts.add_widget(_cell(
            min_text, halign='right',
            text_color=None if header else theme.onSurfaceVariantColor,
        ))
        # Ask order. The fixed gap stays on the icon. Elastic gaps flank the amounts.
        # No outer means no peer slot.
        parts = [
            gutter,
            MDWidget(size_hint_x=None, width=_FIXED_GAP),
            _cell(
                price, width=_PRICE_W, halign='right' if mirror else 'left',
                text_color=None if header else price_color,
            ),
            MDWidget(size_hint_min_x=_SPACER_MIN),
            amounts,
        ]
        if outer is not None:
            parts.append(MDWidget(size_hint_min_x=_SPACER_MIN))
            parts.append(_cell(
                outer, width=_OUTER_MIN, halign='left' if mirror else 'right',
                shorten=not header,
            ))
        # Bids reverse the row, so the price stays on the inner edge.
        if mirror:
            parts.reverse()
        for part in parts:
            self.add_widget(part)


class BookView(MDBoxLayout):
    # What is drawn. Two columns is the default. Stacked is the user's choice.
    stacked = BooleanProperty(False)
    # Saved choice. True keeps the two columns. Narrow width can still force one.
    prefer_columns = BooleanProperty(True)
    narrow = BooleanProperty(False)
    header_height = NumericProperty(_HEADER_H)
    col_min = NumericProperty(_COL_MIN)
    # Height cap for a self-sized book, header included. 0 means no cap.
    max_height = NumericProperty(0)

    def __init__(self, compact=False, **kwargs):
        self.app = App.get_running_app()
        self._bids = []
        self._asks = []
        self._open = None
        self._painted = None
        # Set when the stacked layout is built. The next paint with rows
        # scrolls the spread to mid-view.
        self._center_pending = False
        # Screen opens the swap. Full book passes pubkey and swap type.
        # Compact book passes endpoint and swap type.
        self.on_quote = None
        # Full book only. The screen fetches fresh levels and calls show().
        self.on_refresh = None
        # Full book: peer column, and this instance writes the stack setting.
        # Compact book: one-line header, and a column minimum without the peer slot.
        self.show_peers = not compact
        self.owns_stack = not compact
        # Passed as kwargs so they are set before on_kv_post. A Python-built
        # book runs on_kv_post inside super().__init__.
        if compact:
            kwargs.setdefault('header_height', _ROW_H)
            kwargs.setdefault('col_min', _COMPACT_COL_MIN)
        kwargs.setdefault('prefer_columns', not bool(Setting.get_value(_BOOK_STACK, False)))
        super().__init__(**kwargs)

    def on_max_height(self, *_args):
        self._fit_height()

    def _fit_height(self):
        # Only a book with a fixed height (size_hint_y None) sizes itself. It
        # grows with its rows, and scrolls past max_height. 0 means no cap.
        if self.size_hint_y is not None or not self.ids or self.ids.get('scroll') is None:
            return
        scroll = self.ids.scroll
        scroll.size_hint_y = None
        chrome = self.header_height + self.spacing
        view = self.ids.columns.height
        if self.max_height:
            view = min(view, max(self.max_height - chrome, 0))
        scroll.height = view
        self.height = chrome + view

    def _center_spread(self, *_args):
        # Stacked, asks sit above bids. Put the gap between them mid-view.
        if not self.stacked:
            return
        scroll = self.ids.scroll
        columns = self.ids.columns
        overflow = columns.height - scroll.height
        if overflow <= 0:
            scroll.scroll_y = 1
            return
        spread = columns.padding[1] + self.ids.asks_col.height + columns.spacing / 2
        offset = min(max(spread - scroll.height / 2, 0), overflow)
        scroll.scroll_y = 1 - offset / overflow

    def on_kv_post(self, base_widget):
        # A kv-built book has no ids during __init__, so this is the first point
        # where the columns and header boxes exist.
        self._show_stack()
        self._apply_stack_order()
        self._mount_headers()

    def switch_layout(self):
        if not self.owns_stack or self.narrow:
            return
        self.prefer_columns = not self.prefer_columns
        Setting.set_value(_BOOK_STACK, not self.prefer_columns, 'bool')
        self._show_stack()

    def on_narrow(self, *args):
        # This fires while kv is still building the columns. Wait until they exist.
        if not self.ids or self.ids.get('columns') is None:
            return
        self._show_stack()

    def _show_stack(self):
        # The saved choice, unless this book's own columns are at their minimum.
        stack = (not self.prefer_columns) or self.narrow
        if stack == self.stacked:
            return
        self.stacked = stack

    def show(self, bids, asks):
        # Compact rows are entries. The full book paints price levels.
        if not self.show_peers:
            self._bids = list(bids)
            self._asks = list(asks)
            self._paint()
            return
        key = (
            tuple((lv.swap_type, lv.p2p_price, lv.min_amount, lv.max_amount, lv.count) for lv in bids),
            tuple((lv.swap_type, lv.p2p_price, lv.min_amount, lv.max_amount, lv.count) for lv in asks),
        )
        if key == self._painted:
            return
        self._bids = list(bids)
        self._asks = list(asks)
        self._painted = key
        self._paint()

    def show_offers(self, offers, endpoint=None):
        # Both rails. Bids are dearest first. Asks are cheapest first.
        def entry(offer):
            target = offer.swap_endpoint or endpoint
            release = None
            if target:
                release = lambda endpoint=target, swap_type=offer.swap_type: (
                    self.on_quote(endpoint, swap_type) if self.on_quote is not None else None
                )
            return BookEntry(
                offer.p2p_price, offer.max_amount, offer.min_amount,
                icon=rail_icon(offer.swap_type),
                on_release=release,
            )

        bids = sorted(
            (offer for offer in offers if offer.swap_type in _BID_TYPES),
            key=lambda offer: -offer.p2p_price,
        )
        asks = sorted(
            (offer for offer in offers if offer.swap_type in _ASK_TYPES),
            key=lambda offer: offer.p2p_price,
        )
        self.show([entry(offer) for offer in bids], [entry(offer) for offer in asks])

    def _paint(self):
        if not self.ids or self.ids.get('bids_col') is None:
            return
        scroll = self.ids.scroll
        view_h = top_px = None
        if self.show_peers:
            view_h = scroll.height
            overflow = max(self.ids.columns.height - view_h, 0)
            top_px = (1 - scroll.scroll_y) * overflow
        bid_h, bid_open = self._fill_column(self.ids.bids_col, self._bids, _BID, bid=True)
        ask_h, ask_open = self._fill_column(self.ids.asks_col, self._asks, _ASK, bid=False)
        if self._open is not None and not bid_open and not ask_open:
            task = self._open.get('task')
            self._open = None
            if task is not None and not task.done():
                task.cancel()
        columns = self.ids.columns
        pad = columns.padding
        if self.stacked:
            content_h = bid_h + ask_h + columns.spacing + pad[1] + pad[3]
        else:
            content_h = max(bid_h, ask_h) + pad[1] + pad[3]
        columns.height = content_h
        center = self._center_pending and (self._bids or self._asks)
        if center:
            self._center_pending = False
            Clock.schedule_once(self._center_spread, 0)
        if not self.show_peers:
            self._fit_height()
            return
        if center:
            return
        new_overflow = max(content_h - view_h, 0)
        kept = 1 if not new_overflow else max(0, 1 - top_px / new_overflow)
        scroll.scroll_y = kept
        Clock.schedule_once(lambda dt, y=kept: setattr(scroll, 'scroll_y', y), 0)

    def _fill_column(self, column, rows, wash, bid):
        column.clear_widgets()
        # Stacked asks are reversed, so the best ask is the last row.
        if self.stacked and not bid:
            rows = list(reversed(rows))
        mirror = bid and not self.stacked
        best = len(rows) - 1 if self.stacked and not bid else 0
        red, green, blue, _alpha = wash
        ink = (red, green, blue, 1)
        height = 0
        opened = False
        for index, item in enumerate(rows):
            entry = item
            if self.show_peers:
                entry = BookEntry(
                    item.p2p_price, item.max_amount, item.min_amount,
                    outer=item.count,
                    on_release=lambda item=item, bid=bid: self._toggle(item, bid),
                )
            column.add_widget(self._make_row(
                entry, mirror, ink, wash if index == best else None,
            ))
            if self.show_peers and self._open_here(item, bid):
                band = self._mount_band()
                column.add_widget(band)
                height += band.height
                opened = True
            column.add_widget(MDDivider(size_hint_y=None, height=_DIV_H))
            height += _ROW_H + _DIV_H
        column.height = height
        return height, opened

    def _make_row(self, entry, mirror, ink, wash):
        row = BookRow(
            mirror=mirror,
            price=format_price(
                entry.price, entry.quoted, mirror, offer=not self.show_peers,
            ),
            max_text=str(entry.max_amount),
            min_text=str(entry.min_amount),
            outer=str(entry.outer) if self.show_peers else None,
            icon=entry.icon,
            wash=wash,
            price_color=ink,
        )
        if entry.on_release is not None:
            handler = entry.on_release
            row.bind(on_release=lambda *_args, handler=handler: handler())
        return row

    def _level_types(self, level, bid):
        if level.swap_type:
            return (level.swap_type,)
        # A merged both-row has no single type. Quote each rail on this side.
        return _BID_TYPES if bid else _ASK_TYPES

    def _toggle(self, level, bid):
        state = self._open
        if state is not None and state['price'] == level.p2p_price and state['bid'] == bid:
            self._close_open()
            self._refresh()
            return
        self._close_open()
        node = self.app.taker_p2p_node
        if node is None:
            return
        count = level.count
        if count == 0:
            return
        self._open = {
            'price': level.p2p_price,
            'bid': bid,
            'types': self._level_types(level, bid),
            'count': count,
            'rows': [],
            'task': None,
            'band': None,
            'asking': None,
            'done': False,
        }
        self._painted = None
        self._refresh()
        if self._open is None:
            return
        state = self._open
        state['task'] = asyncio.get_running_loop().create_task(self._run_open(state))

    def _refresh(self):
        # Goes through show(), so the painted key matches what is drawn.
        if self.on_refresh is not None:
            self.on_refresh()

    def _close_open(self):
        state = self._open
        if state is None:
            return
        task = state.get('task')
        self._open = None
        self._painted = None
        if task is not None and not task.done():
            task.cancel()

    def _open_here(self, level, bid):
        state = self._open
        return (
            state is not None
            and state['bid'] == bid
            and state['price'] == level.p2p_price
        )

    def _mount_band(self):
        state = self._open
        band = MDBoxLayout(orientation='vertical', size_hint_y=None, height=0)
        if not state['done']:
            asking = MDBoxLayout(orientation='horizontal', size_hint_y=None, height=_ROW_H)
            asking.add_widget(_cell(
                f"asking {state['count']}", halign='center',
                text_color=self.app.theme_cls.onSurfaceVariantColor,
            ))
            band.add_widget(asking)
            band.height += _ROW_H
            state['asking'] = asking
        # Stacked asks read upward: the best quote sits at the bottom, near the spread.
        quotes = reversed(state['rows']) if self.stacked and not state['bid'] else state['rows']
        for item in quotes:
            band.add_widget(self._quote_row(*item, state['bid']))
            band.height += _ROW_H
        state['band'] = band
        return band

    def _quote_row(self, pubkey, swap_type, base_rate, min_amount, max_amount, bid):
        hue = _BID if bid else _ASK
        red, green, blue, _alpha = hue
        return self._make_row(BookEntry(
            base_rate, max_amount, min_amount,
            outer=_peer_label(pubkey),
            icon=rail_icon(swap_type),
            quoted=True,
            on_release=lambda pubkey=pubkey, swap_type=swap_type: self._select_quote(pubkey, swap_type),
        ), bid and not self.stacked, (red, green, blue, 1), _band_color(hue))

    def _select_quote(self, pubkey, swap_type):
        handler = self.on_quote
        state = self._open
        if handler is None or state is None:
            return
        handler(pubkey, swap_type)

    async def _run_open(self, state):
        if self._open is not state:
            return
        node = self.app.taker_p2p_node
        taker = self.app.taker

        async def drain(swap_type):
            async def quote(endpoint):
                return await taker.query_price(
                    swap_type, p2p_price=state['price'], endpoint=endpoint,
                )

            async for pubkey, got in node.orderbook.quote_level(
                swap_type, state['price'], quote,
            ):
                if self._open is not state:
                    return
                base_rate, min_amount, max_amount = got
                item = (pubkey, swap_type, base_rate, min_amount, max_amount)
                # Highest rate on top for bids, lowest for asks. Ties keep arrival order.
                rows = state['rows']
                rank = 0
                while rank < len(rows) and (
                    rows[rank][2] >= base_rate if state['bid'] else rows[rank][2] <= base_rate
                ):
                    rank += 1
                band = state.get('band')
                if band is not None and band.parent is not None:
                    # The status line stays on top. Children pack upward, so index 0 is the bottom.
                    # Stacked asks put the best quote at the bottom instead.
                    index = rank if self.stacked and not state['bid'] else len(rows) - rank
                    band.add_widget(self._quote_row(*item, state['bid']), index=index)
                    band.height += _ROW_H
                    self._resize_column(state['bid'], _ROW_H)
                rows.insert(rank, item)

        try:
            await asyncio.gather(*(drain(kind) for kind in state['types']))
        except asyncio.CancelledError:
            return
        if self._open is not state:
            return
        state['done'] = True
        if not state['rows']:
            self._close_open()
            self._refresh()
            return
        asking = state.get('asking')
        band = state.get('band')
        if asking is not None and band is not None and asking.parent is band:
            band.remove_widget(asking)
            band.height -= _ROW_H
            self._resize_column(state['bid'], -_ROW_H)
        state['asking'] = None

    def _resize_column(self, bid, delta):
        scroll = self.ids.scroll
        overflow = max(self.ids.columns.height - scroll.height, 0)
        top_px = (1 - scroll.scroll_y) * overflow
        column = self.ids.bids_col if bid else self.ids.asks_col
        column.height += delta
        columns = self.ids.columns
        pad = columns.padding
        if self.stacked:
            content_h = self.ids.bids_col.height + self.ids.asks_col.height + columns.spacing + pad[1] + pad[3]
        else:
            content_h = max(self.ids.bids_col.height, self.ids.asks_col.height) + pad[1] + pad[3]
        columns.height = content_h
        new_overflow = max(content_h - scroll.height, 0)
        kept = 1 if not new_overflow else max(0, 1 - top_px / new_overflow)
        scroll.scroll_y = kept

    def _mount_headers(self, *_args):
        asks = self.ids.get('asks_head') if self.ids else None
        bids = self.ids.get('bids_head') if self.ids else None
        if asks is None or bids is None:
            return
        asks.clear_widgets()
        self._add_header(asks, mirror=False)
        # The bid cells have a minimum width, and a 0-wide box does not clip
        # them, so they paint over the ask header. Drop them while stacked.
        bids.clear_widgets()
        if self.stacked:
            return
        self._add_header(bids, mirror=True)

    def _add_header(self, column, mirror):
        # Bids are right-aligned, so the spaces hold "Price" on the digits.
        # The peer book also shortens that gutter by two characters.
        if self.show_peers:
            max_text, min_text = 'Amount\nMAX ', 'Amount\nMIN '
            outer = 'Offers\nPeers'
            gutter_width = _GAP
        else:
            max_text, min_text = 'MAX', 'MIN'
            outer = None
            gutter_width = _GAP - 2 * _CH if mirror else _GAP
        column.add_widget(BookRow(
            header=True,
            mirror=mirror,
            price=' Price ' if mirror else 'Price',
            max_text=max_text,
            min_text=min_text,
            outer=outer,
            row_height=self.header_height,
            gutter_width=gutter_width,
        ))

    def on_stacked(self, *_args):
        self._center_pending = self.stacked
        self._apply_stack_order()
        self._mount_headers()
        self._paint()

    def _apply_stack_order(self):
        # First child is the top of a vertical box, and the left of a horizontal one.
        # Stacked, asks sit above bids. Side by side, bids stay on the left.
        columns = self.ids.get('columns') if self.ids else None
        if columns is None:
            return
        bids = self.ids.bids_col
        asks = self.ids.asks_col
        columns.remove_widget(bids)
        columns.remove_widget(asks)
        if self.stacked:
            columns.add_widget(asks)
            columns.add_widget(bids)
        else:
            columns.add_widget(bids)
            columns.add_widget(asks)


Builder.load_file(os.path.join(os.path.dirname(__file__), 'book_view.kv'))
