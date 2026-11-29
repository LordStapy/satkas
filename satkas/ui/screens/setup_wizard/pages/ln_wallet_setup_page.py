
import os

from kivy.lang import Builder
from kivy.metrics import dp
from kivymd.app import App
from kivymd.uix.screen import MDScreen
from kivymd.uix.button import MDButton, MDButtonText
from kivymd.uix.widget import MDWidget
from kivymd.uix.dialog import (
    MDDialog, MDDialogButtonContainer, MDDialogContentContainer, MDDialogHeadlineText,
)
from kivymd.uix.label import MDLabel
from kivymd.uix.textfield import MDTextField, MDTextFieldHintText
from kivy.properties import StringProperty, BooleanProperty, ListProperty
import asyncio
from functools import partial


Builder.load_file(os.path.join(os.path.dirname(__file__), 'ln_wallet_setup_page.kv'))


def _registration_error(res):
    if isinstance(res, dict):
        detail = res.get('detail')
        if isinstance(detail, str) and detail:
            return detail
        if isinstance(detail, list) and detail:
            item = detail[0]
            if isinstance(item, dict) and item.get('msg'):
                return item['msg']
            return str(item)
        if res.get('message'):
            return str(res['message'])
        if 'inkey' in res or 'adminkey' in res:
            return 'Registration did not return wallet keys.'
    if isinstance(res, list):
        return 'Registration did not return a wallet.'
    if res:
        return str(res)
    return 'Registration failed.'


class HostedLnbitsDialog(MDDialog):
    def __init__(self, page, **kwargs):
        self.page = page
        self._busy = False
        self.headline = MDDialogHeadlineText(text="Use Hosted LNBits")
        self.disclaimer = MDLabel(
            text=(
                "This server is hosted by a third party, so your IP address "
                "will be visible to them. An invitation code is required."
            ),
            adaptive_height=True,
            theme_text_color="Secondary",
        )
        self.code_field = MDTextField(
            MDTextFieldHintText(text="Invitation code"),
            mode="outlined",
            multiline=False,
            size_hint_y=None,
            height=dp(56),
        )
        self.code_field.bind(text=lambda *_: self._sync_register())
        self.error_label = MDLabel(
            text="",
            size_hint_y=None,
            height=0,
            theme_text_color="Error",
        )
        self._content = MDDialogContentContainer(
            self.disclaimer,
            self.code_field,
            self.error_label,
            orientation="vertical",
            spacing=dp(12),
        )
        self.dismiss_button = MDButton(
            MDButtonText(text="Dismiss"),
            style="text",
            on_release=lambda *_: self.dismiss(),
        )
        app = App.get_running_app()
        self.register_button = MDButton(
            MDButtonText(
                text="Register",
                disabled_color=app.theme_cls.onSecondaryContainerColor,
            ),
            style="filled",
            disabled=True,
            opacity=0.5,
            md_bg_color_disabled=app.theme_cls.secondaryContainerColor,
            on_release=self._on_register,
        )
        self._buttons = MDDialogButtonContainer(
            MDWidget(),
            self.dismiss_button,
            self.register_button,
            spacing=dp(12),
        )
        super().__init__(
            self.headline,
            self._content,
            self._buttons,
            auto_dismiss=False,
            **kwargs,
        )

    def _sync_register(self):
        disabled = self._busy or not self.code_field.text.strip()
        self.register_button.disabled = disabled
        self.register_button.opacity = 0.5 if disabled else 1

    def show_form(self):
        self._busy = False
        self.headline.text = "Use Hosted LNBits"
        self.code_field.text = ""
        self.error_label.text = ""
        self.error_label.adaptive_height = False
        self.error_label.height = 0
        self._content.clear_widgets()
        self._content.add_widget(self.disclaimer)
        self._content.add_widget(self.code_field)
        self._content.add_widget(self.error_label)
        self._buttons.clear_widgets()
        self._buttons.add_widget(MDWidget())
        self._buttons.add_widget(self.dismiss_button)
        self._buttons.add_widget(self.register_button)
        self._sync_register()

    def show_error(self, message):
        self._busy = False
        self.error_label.adaptive_height = True
        self.error_label.text = message
        self._sync_register()

    def show_credentials(self, username, password, note):
        self._busy = False
        self.headline.text = "LNBits account created"
        self._content.clear_widgets()
        self._content.add_widget(MDLabel(
            text=f"Username: {username}\nPassword: {password}",
            adaptive_height=True,
            allow_selection=True,
        ))
        self._content.add_widget(MDLabel(
            text=note,
            adaptive_height=True,
            theme_text_color="Secondary",
        ))
        self._buttons.clear_widgets()
        self._buttons.add_widget(MDWidget())
        self._buttons.add_widget(MDButton(
            MDButtonText(text="OK"),
            style="text",
            on_release=lambda *_: self.dismiss(),
        ))

    def _on_register(self, *_):
        code = self.code_field.text.strip()
        if not code or self._busy:
            return
        self._busy = True
        self.error_label.text = ""
        self.error_label.adaptive_height = False
        self.error_label.height = 0
        self._sync_register()
        asyncio.create_task(self.page.register_hosted_account(code, self))


class LnWalletSetupPage(MDScreen):
    """
    Lightning Network wallet setup page for the setup wizard.
    Allows users to select and configure their LN wallet implementation.
    """

    step_title = StringProperty("Lightning Wallet Setup")
    selected_wallet_type = StringProperty('external')
    wallet_types = ListProperty([
        {'name': 'External Wallet', 'value': 'external', 'description': 'Use an external Lightning Network wallet'},
        {'name': 'LNBits', 'value': 'lnbits', 'description': 'Connect to an LNBits instance'},
        {'name': 'LNCLI (LND)', 'value': 'lncli', 'description': 'Connect to a local LND node via lncli'},
    ])

    # LNBits configuration fields
    base_url = StringProperty('')
    read_api_key = StringProperty('')
    admin_api_key = StringProperty('')

    # LND / lncli configuration fields
    lncli_bin = StringProperty('')
    rpc_server = StringProperty('')

    is_validating = BooleanProperty(False)
    validation_message = StringProperty('')
    is_configured = BooleanProperty(False)
    show_fallback_prompt = BooleanProperty(False)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.on_back = None  # Callback to navigate to previous page
        self.on_next = None  # Callback to navigate to next page
        self.service = None
        self.service_manager = None

    def on_enter(self):
        """Called when the page is entered."""
        # Get the service manager
        from kivy.app import App
        app = App.get_running_app()
        self.service_manager = app.service_manager

        # Get current LN wallet service and type
        self.service = self.service_manager.ln_wallet_service
        self.selected_wallet_type = self._get_wallet_type_from_service()

        # Load configuration based on wallet type
        self._load_wallet_config()

        # Reset validation state
        self.is_validating = False
        self.validation_message = ''
        self.is_configured = False
        self.show_fallback_prompt = False

    def _get_wallet_type_from_service(self):
        """Determine wallet type from current service."""
        service_type = type(self.service).__name__
        if 'LNBits' in service_type:
            return 'lnbits'
        elif 'Lncli' in service_type:
            return 'lncli'
        else:
            return 'external'

    def _load_wallet_config(self):
        """Load configuration for the selected wallet type."""
        if self.selected_wallet_type == 'external':
            self.base_url = ''
            self.read_api_key = ''
            self.admin_api_key = ''
            self.lncli_bin = ''
            self.rpc_server = ''
        elif self.selected_wallet_type == 'lncli':
            self.lncli_bin = getattr(self.service, 'lncli_bin', '') or ''
            self.rpc_server = getattr(self.service, 'rpc_server', '') or ''
            self.base_url = ''
            self.read_api_key = ''
            self.admin_api_key = ''
        elif self.selected_wallet_type == 'lnbits':
            self.base_url = getattr(self.service, 'base_url', '')
            self.read_api_key = getattr(self.service, 'read_api_key', '')
            self.admin_api_key = getattr(self.service, 'admin_api_key', '')
            self.lncli_bin = ''
            self.rpc_server = ''

    def on_wallet_type_selected(self, wallet_type):
        """Called when user selects a wallet type."""
        print(f"DEBUG: on_wallet_type_selected called with: {wallet_type}")
        print(f"DEBUG: current selected_wallet_type: {self.selected_wallet_type}")
        if self.selected_wallet_type != wallet_type:
            self.selected_wallet_type = wallet_type
        # Update service manager preference
        self.service_manager.set_preferred_ln_wallet(wallet_type)
        # Get the new service
        self.service = self.service_manager.ln_wallet_service
        # Load its configuration
        self._load_wallet_config()

    def on_base_url_text(self, text):
        """Called when base URL text changes."""
        self.base_url = text
        if self.selected_wallet_type != 'lnbits':
            return
        self.service.base_url = text
        task = asyncio.create_task(self.service.detect())
        task.add_done_callback(partial(self.service_detection_cb, self))
        # ??? should we add a progress indicator somewhere?

    @staticmethod
    def service_detection_cb(cls, task):
        """Called when service detection is complete."""
        res = task.result()
        print(f"Service detection result: {res}")
        if res:
            pass
            # ToDo: enable other fields (currently displayed at all times)
        else:
            # provide some error message to the user
            pass

    def on_read_api_key_text(self, text):
        """Called when read API key text changes."""
        self.read_api_key = text

    def on_admin_api_key_text(self, text):
        """Called when admin API key text changes."""
        self.admin_api_key = text

    def on_lncli_bin_text(self, text):
        self.lncli_bin = text

    def on_rpc_server_text(self, text):
        self.rpc_server = text

    def use_defaults(self):
        """Use default configuration for the selected wallet type."""
        if self.selected_wallet_type == 'lnbits':
            self.base_url = getattr(self.service, 'default_base_url', 'http://127.0.0.1:5000')
        elif self.selected_wallet_type == 'lncli':
            self.lncli_bin = getattr(self.service, 'default_lncli', 'lncli')
            self.rpc_server = getattr(self.service, 'default_rpc_server', '127.0.0.1:10009')

    def show_fallback_dialog(self):
        if not getattr(self, 'fallback_dialog', None):
            self.fallback_dialog = HostedLnbitsDialog(self)
        self.fallback_dialog.show_form()
        self.fallback_dialog.open()

    async def register_hosted_account(self, invitation_code, dialog):
        self.service.base_url = self.service.fallback_base_url
        self.base_url = self.service.base_url
        try:
            result = await self.service.register_new_account(invitation_code=invitation_code)
        except Exception as e:
            dialog.show_error(str(e))
            return
        if not isinstance(result, dict) or not result.get('username') or not result.get('password'):
            dialog.show_error(_registration_error(result))
            return
        self.read_api_key = self.service.read_api_key or ''
        self.admin_api_key = self.service.admin_api_key or ''
        note = "You can retrieve these from settings later."
        try:
            self.service.save_config()
        except Exception:
            note = "These settings were not saved. Copy them now."
        if not dialog._is_open:
            dialog.open()
        dialog.show_credentials(result['username'], result['password'], note)

    async def validate_configuration(self):
        """Validate the current wallet configuration."""
        if self.is_validating:
            return

        self.is_validating = True
        self.validation_message = 'Validating wallet configuration...'

        try:
            # Update service configuration based on selected type
            if self.selected_wallet_type == 'lncli':
                if hasattr(self.service, 'lncli_bin'):
                    self.service.lncli_bin = self.lncli_bin
                if hasattr(self.service, 'rpc_server'):
                    self.service.rpc_server = self.rpc_server

            elif self.selected_wallet_type == 'lnbits':
                if hasattr(self.service, 'base_url'):
                    self.service.base_url = self.base_url
                if hasattr(self.service, 'read_api_key'):
                    self.service.read_api_key = self.read_api_key
                if hasattr(self.service, 'admin_api_key'):
                    self.service.admin_api_key = self.admin_api_key

            # Attempt detection
            detected = await self.service.detect()
            validated = await self.service.validate()
            if detected and validated:
                self.validation_message = f'{self.service.service_name} connected and ready!'
                self.is_configured = True
                # self.service.save_config()
            else:
                self.validation_message = f'{self.service.service_name} not accessible with current settings.'
                # Check if we should offer fallback for base_url
                if (self.selected_wallet_type == 'lnbits' and
                    not self.base_url and
                    hasattr(self.service, 'fallback_base_url')):
                    self.show_fallback_prompt = True
                    self.show_fallback_dialog()
                    self.validation_message += ' Would you like to use a hosted LNBits server?'
                else:
                    self.is_configured = False

        except Exception as e:
            self.validation_message = f'Validation failed: {str(e)}'
            self.is_configured = False
        finally:
            self.is_validating = False

    def validate_and_complete(self):
        """Validate configuration and complete setup if successful."""
        asyncio.create_task(self._validate_and_complete())

    async def _validate_and_complete(self):
        """Async helper for validate_and_complete."""
        await self.validate_configuration()
        if self.is_configured and self.on_next:
            self.on_next()

    def go_back(self):
        """Navigate to previous page."""
        if self.on_back:
            self.on_back()
