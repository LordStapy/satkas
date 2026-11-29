import os
from math import ceil

from kivy.app import App
from kivy.lang import Builder
from kivy.metrics import dp, sp
from kivy.properties import BooleanProperty, StringProperty
from kivymd.uix.boxlayout import MDBoxLayout
from kivymd.uix.screen import MDScreen
from kivymd.uix.button import MDButton, MDButtonText
from kivymd.uix.card import MDCard
from kivymd.uix.dialog import (
    MDDialog,
    MDDialogButtonContainer,
    MDDialogContentContainer,
    MDDialogHeadlineText,
)
from kivymd.uix.label import MDLabel
from kivymd.uix.widget import MDWidget

from satkas.core.db.models import MakerWallet, Setting, TakerWallet
from satkas.ui.common import AdaptiveCardGrid


Builder.load_file(os.path.join(os.path.dirname(__file__), 'settings_screen.kv'))


class SettingsSection(MDBoxLayout):
    title = StringProperty('')
    shown = BooleanProperty(False)


class SettingsRow(MDCard):
    text = StringProperty('')


class SettingsScreen(MDScreen):
    def __init__(self, **kwargs):
        self.app = App.get_running_app()
        self._dialog = None
        super().__init__(**kwargs)
        self.name = 'settings_screen'

    def on_enter(self):
        self.app.root.get_screen('main_screen').children[0].ids.top_bar_title.text = 'Settings'
        self._fill_wallets()
        self._fill_lightning()

    def on_leave(self):
        if self._dialog is not None:
            self._dialog.dismiss()
            self._dialog = None

    def _fill_wallets(self):
        taker = TakerWallet.get_or_none()
        maker = MakerWallet.get_or_none()
        rows = []
        if taker and maker:
            rows.append(("Show taker mnemonic", "Taker mnemonic", taker.mnemonic))
            rows.append(("Show maker mnemonic", "Maker mnemonic", maker.mnemonic))
        elif taker:
            rows.append(("Show mnemonic", "Mnemonic", taker.mnemonic))
        elif maker:
            rows.append(("Show maker mnemonic", "Maker mnemonic", maker.mnemonic))

        section = self.ids.satkas_keys
        box = section.ids.buttons
        box.clear_widgets()
        for label, title, mnemonic in rows:
            box.add_widget(SettingsRow(
                text=label,
                on_release=lambda *_, title=title, mnemonic=mnemonic: self._open_mnemonic(title, mnemonic),
            ))
        section.shown = bool(rows)

    def _fill_lightning(self):
        username = Setting.get_value("service.lnbits.username") or ""
        password = Setting.get_value("service.lnbits.password") or ""
        section = self.ids.lightning
        box = section.ids.buttons
        box.clear_widgets()
        if username or password:
            box.add_widget(SettingsRow(
                text="Show hosted LNBits credentials",
                on_release=lambda *_: self._open_lnbits(username, password),
            ))
        section.shown = bool(username or password)

    def _open_lnbits(self, username, password):
        self._open_dialog(
            "Hosted LNBits",
            self._credential_label("Username", username),
            self._credential_label("Password", password),
        )

    def _credential_label(self, caption, value):
        label = MDLabel(
            text=f"{caption}: {value}",
            shorten=False,
            halign="left",
            valign="top",
            size_hint_y=None,
            allow_selection=True,
        )
        label.bind(width=lambda widget, width: setattr(widget, "text_size", (width, None)))
        label.bind(texture_size=lambda widget, size: setattr(widget, "height", size[1]))
        return label

    def _open_mnemonic(self, title, mnemonic):
        ch = ceil(sp(14) * 1229 / 2048)
        grid = AdaptiveCardGrid(
            size_hint=(None, None),
            adaptive_height=True,
            spacing=dp(8),
            max_card_width=ch * 13,
            max_cols=4,
            pos_hint={"center_x": 0.5},
        )
        for n, word in enumerate(mnemonic.split(), start=1):
            grid.add_widget(MDLabel(
                text=f"{n:>2}. {word}",
                shorten=False,
                theme_font_name="Custom",
                font_name="RobotoMono",
                font_style="Body",
                role="medium",
                halign="left",
                valign="middle",
                size_hint_y=None,
                height=dp(24),
            ))
        self._open_dialog(title, grid)

    def _open_dialog(self, title, *widgets):
        if self._dialog is not None:
            self._dialog.dismiss()
        dialog = MDDialog(
            MDDialogHeadlineText(text=title, halign="center"),
            MDDialogContentContainer(*widgets, orientation="vertical", spacing=dp(8)),
            MDDialogButtonContainer(
                MDWidget(),
                MDButton(
                    MDButtonText(text="Close"),
                    style="text",
                    on_release=lambda *_: dialog.dismiss(),
                ),
            ),
        )
        self._dialog = dialog
        dialog.open()
