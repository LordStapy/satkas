
import datetime
import os

from kivy.app import App
from kivy.clock import Clock
from kivy.lang import Builder
from kivy.metrics import dp
from kivy.properties import BooleanProperty
from kivy.uix.screenmanager import SlideTransition
# Imported so the kv rules resolve. Kivy registers these on import.
from kivymd.uix.boxlayout import MDBoxLayout
from kivymd.uix.button import MDButton, MDButtonText, MDIconButton
from kivymd.uix.card import MDCard
from kivymd.uix.dialog import (
    MDDialog,
    MDDialogButtonContainer,
    MDDialogContentContainer,
)
from kivymd.uix.label import MDIcon, MDLabel
from kivymd.uix.widget import MDWidget

from satkas.ui.common import AdaptiveCardGrid  # used by the kv
from satkas.ui.screens.explore_screen.book_view import BookView

from satkas.core.db.models import P2PNode
from kivymd.uix.screen import MDScreen


_VIEWS = ('Orderbook', 'Peers')
# Share of the window height the peer dialog may take before its book scrolls.
_DIALOG_MAX_H = 0.9

Builder.load_file(os.path.join(os.path.dirname(__file__), 'explore_screen.kv'))


def _dialog_chip(text, bg):
    chip = MDBoxLayout(
        adaptive_size=True,
        padding=(dp(10), dp(4)),
        radius=[dp(14)],
        md_bg_color=bg,
        pos_hint={'center_y': 0.5},
    )
    chip.add_widget(MDLabel(text=text, adaptive_size=True, role='small'))
    return chip


def _endpoint_row(subtitle, value, extra=''):
    # The onion shortens from the center once its width is known.
    row = MDBoxLayout(orientation='horizontal', size_hint_y=None, height=dp(24), spacing=dp(8))
    row.add_widget(MDLabel(text=f'{subtitle}:', adaptive_width=True)) #, size_hint_x=None, width=dp(64)))
    onion = MDLabel(text=value, shorten=True, shorten_from='center')
    onion.bind(width=lambda widget, width: setattr(widget, 'text_size', (width, None)))
    row.add_widget(onion)
    if extra:
        row.add_widget(MDLabel(text=extra, size_hint_x=None, width=dp(96)))
    return row


class ExploreScreen(MDScreen):
    # What the user chose. The width check can force a stack later without
    # changing this. False: two columns. True: stacked.
    prefer_stack = BooleanProperty(False)
    # False: bids on the left edge, asks on the right. True: both on the left.
    vertical_stack = BooleanProperty(False)
    # True when two columns do not fit. The switch button hides.
    book_narrow = BooleanProperty(False)

    def __init__(self, **kwargs):
        self.app = App.get_running_app()
        self._slide = SlideTransition()
        self._rail = 'off-chain'
        self._painted = None
        self._peers_key = None
        self._peer_dialog = None
        self._book_clock = None
        self._open = None
        self._book_sized = False
        super().__init__(**kwargs)
        self.name = 'explore_screen'

    def on_kv_post(self, base_widget):
        self.ids.panels.transition = self._slide
        book = self.ids.book
        book.on_quote = self._open_book_swap
        book.on_refresh = self._paint_book
        self._sync_book_layout()
        book.bind(prefer_columns=self._sync_book_layout, narrow=self._sync_book_layout)

    def on_enter(self):
        self.app.root.get_screen('main_screen').children[0].ids.top_bar_title.text = 'Explore'
        self._refresh()
        self._book_clock = Clock.schedule_interval(self._refresh, 1)

    def on_leave(self):
        self._close_open()
        if self._peer_dialog is not None:
            self._peer_dialog.dismiss()
            self._peer_dialog = None
        if self._book_clock is not None:
            self._book_clock.cancel()
            self._book_clock = None

    def switch_view(self, bar, item, item_icon, item_text):
        panels = self.ids.panels
        if item_text not in _VIEWS or panels.current == item_text or panels.transition.is_active:
            return
        if item_text != 'Orderbook':
            self._close_open()
        self._slide.direction = (
            'left' if _VIEWS.index(item_text) > _VIEWS.index(panels.current) else 'right'
        )
        panels.current = item_text
        self._refresh()

    def _refresh(self, *_args):
        self._paint_book()
        self._paint_peers()

    def set_rail(self, rail):
        if rail == self._rail:
            return
        self._close_open()
        self._rail = rail
        self._paint_book()

    def _cell(self, text, hint=None, width=None, secondary=False, halign='left', text_color=None):
        if text_color is None:
            text_color = self.app.theme_cls.onSurfaceVariantColor if secondary else self.app.theme_cls.onSurfaceColor
        label = MDLabel(
            text=str(text),
            size_hint_x=hint,
            theme_font_name="Custom",
            font_name="RobotoMono",
            halign=halign,
            theme_text_color='Custom',
            text_color=text_color,
        )
        if width is not None:
            if hint is not None:
                label.size_hint_min_x = width
            else:
                label.width = width
        label.bind(size=lambda widget, *_: setattr(widget, 'text_size', widget.size))
        return label

    def _sync_book_layout(self, *_args):
        book = self.ids.book
        button = self.ids.book_layout
        button.icon = 'view-split-horizontal' if book.prefer_columns else 'view-split-vertical'
        button.disabled = book.narrow
        button.opacity = 0 if book.narrow else 1
        button.width = 0 if book.narrow else dp(48)
        self.ids.book_toolbar.spacing = 0 if book.narrow else dp(8)

    def _paint_book(self, *_args):
        if self.ids.panels.current != 'Orderbook':
            return
        node = self.app.taker_p2p_node
        if node is None:
            bids, asks = (), ()
        else:
            bids, asks = node.orderbook.levels(self._rail)
        self.ids.book.show(bids, asks)

    def _close_open(self):
        book = self.ids.get('book') if self.ids else None
        if book is not None:
            book._close_open()

    def _open_book_swap(self, pubkey, swap_type):
        node = getattr(self.app, 'taker_p2p_node', None)
        state = self.ids.book._open
        if node is None or state is None:
            return
        endpoint = next((
            offer.swap_endpoint
            for offer in node.orderbook.makers_at(swap_type, state['price'])
            if offer.pubkey == pubkey and offer.swap_endpoint
        ), None)
        self._open_swap(endpoint, swap_type)

    def _open_swap(self, endpoint, swap_type=None):
        # Peer, and side when a row named one. The previous size is dropped so the
        # next quote is for whatever the user types. A live swap is left alone.
        if not endpoint:
            return
        swap = self.app.quick_swap_v2_screen
        if not swap.controller.is_active:
            editor = swap.ids.swap_editor
            if swap_type:
                editor.swap_mode = 'onchain' if swap_type in ('kas2btc', 'btc2kas') else 'offchain'
                editor.swap_direction = swap_type
            editor.kas_amount = 0
            editor.btc_amount = 0
            editor.anchor_field = "none"
            editor.last_quote = None
            editor.quote_failed = False
            editor.is_fetching_rate = False
            editor.get_send_amount_display()
            editor.get_receive_amount_display()
            editor.validate()
            swap.ids.invoice_field.clear_stored()
            selector = swap.ids.peer_selector
            selector.selected_peer = endpoint
            selector.actual_peer = endpoint
            selector.update_status('checking', 'Connecting to peer...')
        self.app.root.get_screen('main_screen').children[0].select_nav_screen('quick_swap_v2_screen')

    def _paint_peers(self, *_args):
        if self.ids.panels.current != 'Peers':
            return
        node = getattr(self.app, 'taker_p2p_node', None)
        online = set(node.online_makers()) if node is not None else set()
        cutoff = datetime.datetime.now() - datetime.timedelta(hours=24)
        rows = list(P2PNode.select().where(
            (P2PNode.role == 'server')
            & (P2PNode.ignored == False)
            & P2PNode.last_seen.is_null(False)
            & (P2PNode.last_seen >= cutoff)
        ))
        rows.sort(key=lambda row: (not row.favourite, row.pubkey not in online, -row.score))
        key = tuple(
            (row.pubkey, row.alias, row.favourite, row.score, row.pubkey in online)
            for row in rows
        )
        if key == self._peers_key:
            return
        self._peers_key = key
        grid = self.ids.peer_grid
        grid.clear_widgets()
        for row in rows:
            grid.add_widget(self._peer_card(row, row.pubkey in online))
        grid._reflow()

    def _peer_card(self, row, online):
        card = MDCard(
            orientation='horizontal',
            padding=dp(12),
            spacing=dp(8),
            size_hint_y=None,
            height=dp(72),
            on_release=lambda *_, pubkey=row.pubkey: self._show_peer(pubkey),
        )
        text = MDBoxLayout(orientation='vertical')
        text.add_widget(self._cell(row.alias or row.pubkey[:8], hint=1))
        text.add_widget(self._cell('online' if online else 'offline', hint=1, secondary=True))
        card.add_widget(text)
        if row.favourite:
            card.add_widget(MDIcon(icon='star', pos_hint={'center_y': 0.5}))
        return card

    def _toggle_favourite(self, peer, star):
        peer.favourite = not peer.favourite
        peer.save(only=[P2PNode.favourite])
        star.icon = 'star' if peer.favourite else 'star-outline'
        self._paint_peers()

    def _generate_info_box(self, peer):
        # Later blocks add their own widgets under the card. They do not have
        # to match the endpoint rows. Clearnet is not enabled, so
        # clearnet_swap_endpoint and clearnet_p2p_endpoint stay unused for now.
        card = MDBoxLayout(
            orientation='vertical',
            adaptive_height=True,
            padding=(dp(8), dp(8)),
            spacing=dp(2),
            radius=[dp(12)],
            # The dialog is already the lightest surface, so the card sits darker.
            md_bg_color=self.app.theme_cls.surfaceContainerColor,
        )
        #head.add_widget(_dialog_chip(
        #    f'Score {row.score}',
        #    self.app.theme_cls.surfaceContainerHighestColor,
        #))
        card.add_widget(MDLabel(
            text=f"[b]Score:[/b] {peer.score}",
            markup=True,
            adaptive_height=True,
        )
        )
        swap = peer.swap_endpoint or ''
        p2p = peer.p2p_endpoint or ''
        if swap or p2p:
            card.add_widget(MDLabel(
                text='[b]Endpoints[/b]',
                markup=True,
                adaptive_height=True,
            ))
            if swap and p2p.startswith(f'{swap}:'):
                card.add_widget(_endpoint_row('Swap', swap))
                card.add_widget(_endpoint_row('p2p', f'{p2p[len(swap) + 1:]}'))
            else:
                if swap:
                    card.add_widget(_endpoint_row('Swap', swap))
                if p2p:
                    card.add_widget(_endpoint_row('P2P', p2p))
        return card

    def _show_peer(self, pubkey):
        row = P2PNode.get_or_none(P2PNode.pubkey == pubkey)
        if row is None:
            return
        if self._peer_dialog is not None:
            self._peer_dialog.dismiss()
        node = getattr(self.app, 'taker_p2p_node', None)
        online = pubkey in node.online_makers() if node is not None else False
        head = MDBoxLayout(
            orientation='horizontal',
            adaptive_height=True,
            spacing=dp(8),
        )
        head.add_widget(MDLabel(
            text=f'[b]{row.alias or pubkey[:8]}[/b]',
            markup=True,
            font_style='Title',
            role='large',
            adaptive_size=True,
            pos_hint={'center_y': 0.5},
        ))
        head.add_widget(_dialog_chip(
            'Online' if online else 'Offline',
            (0.357, 0.839, 0.604, 0.28) if online else self.app.theme_cls.surfaceContainerHighestColor,
        ))
        #head.add_widget(_dialog_chip(
        #    f'Score {row.score}',
        #    self.app.theme_cls.surfaceContainerHighestColor,
        #))
        head.add_widget(MDWidget())
        star = MDIconButton(
            icon='star' if row.favourite else 'star-outline',
            style='standard',
            size_hint=(None, None),
            size=(dp(24), dp(24)),
            pos_hint={'center_y': 0.5},
            theme_icon_color='Custom',
            icon_color=self.app.theme_cls.onSurfaceColor,
        )
        star.bind(on_release=lambda *_args, peer=row, button=star: self._toggle_favourite(peer, button))
        head.add_widget(star)
        body = MDBoxLayout(
            orientation='vertical', 
            adaptive_height=True, 
            spacing=dp(8),
        )
        body.add_widget(head)
        info = self._generate_info_box(row)
        if info is not None:
            body.add_widget(info)
        offers = node.orderbook.offers_of(pubkey) if node is not None else []
        book = None
        if offers:
            book = BookView(compact=True, size_hint_y=None)
            book.on_quote = self._swap_from_peer
            book.show_offers(offers, row.swap_endpoint)
            body.add_widget(book)
        buttons = [MDWidget()]
        if row.swap_endpoint:
            buttons.append(MDButton(
                MDButtonText(text='Swap with this peer'),
                style='text',
                on_release=lambda *_, endpoint=row.swap_endpoint: self._swap_from_peer(endpoint, None),
            ))
        buttons.append(MDButton(
            MDButtonText(text='Close'),
            style='text',
            on_release=lambda *_: self._peer_dialog.dismiss(),
        ))
        self._peer_dialog = MDDialog(
            MDDialogContentContainer(body),
            MDDialogButtonContainer(*buttons),
            auto_dismiss=True,
        )
        self._peer_dialog.ids.container.children[0].height = dp(16)
        self._peer_dialog.ids.container.children[-1].height = dp(8)
        self._peer_dialog.ids.container.padding = [dp(12), 0, dp(12), 0]
        # KivyMD caps a dialog at 560dp and resets that on resize. Size from this screen.
        win = self.get_root_window()
        if win is not None:
            win.unbind(on_resize=self._peer_dialog.update_width)

        def _fit(*_args):
            dialog = self._peer_dialog
            if dialog is None:
                return
            dialog.width = min(dp(960), self.width * 0.95)
            win = self.get_root_window()
            if book is not None and win is not None:
                # Everything in the dialog except the book. The book takes the rest of
                # the height cap, and scrolls past it.
                chrome = max(dialog.height - book.height, 0)
                book.max_height = max(win.height * _DIALOG_MAX_H - chrome, book.header_height)

        self.bind(size=_fit)
        self._peer_dialog.bind(height=_fit)
        self._peer_dialog.bind(on_dismiss=lambda *_: self.unbind(size=_fit))
        _fit()
        self._peer_dialog.open()

    def _swap_from_peer(self, endpoint, swap_type):
        dialog = self._peer_dialog
        self._peer_dialog = None
        if dialog is not None:
            dialog.dismiss()
        self._open_swap(endpoint, swap_type)
