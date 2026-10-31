"""Custom SSH connection form for an EC2 instance."""

from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from botocore.exceptions import BotoCoreError, ClientError
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, RadioButton, RadioSet, Select, Static

from aws_ssh_utils.connection import Target, list_ssh_key_files
from aws_ssh_utils.ec2_utils import ec2_name, guess_ec2_user

if TYPE_CHECKING:
    from mypy_boto3_ec2 import EC2Client
    from mypy_boto3_ec2.type_defs import InstanceTypeDef


class CustomConnection(ModalScreen[Target | None]):
    DEFAULT_CSS = """
    CustomConnection { align: center middle; }
    CustomConnection > Vertical {
        width: 64;
        max-width: 95%;
        height: auto;
        max-height: 95%;
        overflow-y: auto;
        padding: 1 2;
        border: round $accent;
        background: $surface;
    }
    CustomConnection Label { margin-top: 1; }
    CustomConnection RadioSet { width: 1fr; height: auto; }
    CustomConnection Horizontal { height: auto; margin-top: 1; align-horizontal: right; }
    CustomConnection Button { margin-left: 1; }
    CustomConnection #custom-error { color: $error; height: auto; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [Binding('escape', 'cancel', 'Cancel')]

    def __init__(self, ec2: 'EC2Client', instance: 'InstanceTypeDef'):
        super().__init__()
        self.ec2 = ec2
        self.instance = instance

    def compose(self) -> ComposeResult:
        private = self.instance.get('PrivateIpAddress', '')
        public = self.instance.get('PublicIpAddress', '')
        with Vertical():
            yield Static(f'Custom connection — {ec2_name(self.instance)}', markup=False)
            yield Label('SSH key')
            yield Select([('Default keys / SSH agent', '')], allow_blank=False, id='custom-key', disabled=True)
            yield Label('Address')
            with RadioSet(id='custom-address'):
                yield RadioButton(f'Private: {private or "unavailable"}', value=bool(private), disabled=not private, id='private')
                yield RadioButton(
                    f'Public: {public or "unavailable"}',
                    value=bool(public and not private),
                    disabled=not public,
                    id='public',
                )
            yield Label('User')
            yield Input(placeholder='Detecting username…', id='custom-user', disabled=True)
            yield Static('', id='custom-error', markup=False)
            with Horizontal():
                yield Button('Cancel', id='custom-cancel')
                yield Button('Connect', variant='primary', id='custom-connect', disabled=True)

    def on_mount(self):
        self.load_defaults()

    @work(thread=True, exit_on_error=False)
    def load_defaults(self):
        keys = list_ssh_key_files()
        error = ''
        try:
            user = guess_ec2_user(self.ec2, self.instance)
        except (BotoCoreError, ClientError):
            user = ''
            error = 'Could not detect the username. Enter the SSH user.'
        self.app.call_from_thread(self.set_defaults, keys, user, error)

    def set_defaults(self, keys: list[str], user: str, error: str):
        if not self.is_mounted:
            return
        select = self.query_one('#custom-key', Select)
        select.set_options([('Default keys / SSH agent', ''), *((key, key) for key in keys)])
        key_name = self.instance.get('KeyName')
        select.value = next((key for key in keys if key_name in (Path(key).name, Path(key).stem)), '')
        select.disabled = False
        user_input = self.query_one('#custom-user', Input)
        user_input.value = user
        user_input.placeholder = 'SSH username'
        user_input.disabled = False
        self.query_one('#custom-error', Static).update(error)
        self.query_one('#custom-connect', Button).disabled = False

    def on_input_changed(self, event: Input.Changed):
        event.stop()

    def action_cancel(self):
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed):
        event.stop()
        if event.button.id == 'custom-cancel':
            self.action_cancel()
            return
        user_input = self.query_one('#custom-user', Input)
        user = user_input.value.strip()
        error = self.query_one('#custom-error', Static)
        if not user or any(char.isspace() for char in user):
            error.update('Enter an SSH username without spaces.')
            user_input.focus()
            return
        address = self.query_one('#custom-address', RadioSet).pressed_button
        ip = self.instance.get('PublicIpAddress' if address and address.id == 'public' else 'PrivateIpAddress', '')
        if not ip:
            error.update('This instance has no available IP address.')
            return
        key = self.query_one('#custom-key', Select).value
        self.dismiss(
            Target(
                instance_id=self.instance.get('InstanceId', ''),
                ip=ip,
                user=user,
                key_file=key if isinstance(key, str) and key else None,
                ssh_only=True,
            ),
        )
