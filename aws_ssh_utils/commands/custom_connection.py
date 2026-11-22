"""Custom SSH connection form for an EC2 instance."""

from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from botocore.exceptions import BotoCoreError, ClientError
from rich.text import Text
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
    CustomConnection #tunnel-group { height: auto; border: round $border; padding: 0 1; margin-top: 1; }
    CustomConnection #tunnel-settings { height: auto; display: none; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [Binding('escape', 'cancel', 'Cancel')]

    def __init__(self, ec2: 'EC2Client', instance: 'InstanceTypeDef', instances: 'list[InstanceTypeDef] | None' = None):
        super().__init__()
        self.ec2 = ec2
        self.instance = instance
        self.tunnel_instances = {
            instance_id: i
            for i in (instances or [])
            if (instance_id := i.get('InstanceId')) and instance_id != instance.get('InstanceId')
        }
        self.keys: list[str] = []
        self.tunnel_generation = 0

    def compose(self) -> ComposeResult:
        private = self.instance.get('PrivateIpAddress', '')
        public = self.instance.get('PublicIpAddress', '')
        tunnel_options: list[tuple[Text | str, str]] = [('No tunnel', '')]
        for instance_id, instance in sorted(self.tunnel_instances.items(), key=lambda pair: ec2_name(pair[1]).casefold()):
            addresses = ' / '.join(ip for field in ('PublicIpAddress', 'PrivateIpAddress') if (ip := instance.get(field)))
            tunnel_options.append((Text(f'{ec2_name(instance)} — {instance_id} — {addresses}'), instance_id))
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
            with Vertical(id='tunnel-group'):
                yield Label('Tunnel')
                yield Select(
                    tunnel_options,
                    allow_blank=False,
                    type_to_search=True,
                    id='tunnel-instance',
                    disabled=True,
                    tooltip='Open and type to search by name, instance ID or IP address.',
                )
                with Vertical(id='tunnel-settings'):
                    yield Label('SSH key')
                    yield Select([('Default keys / SSH agent', '')], allow_blank=False, id='tunnel-key')
                    yield Label('Address')
                    with RadioSet(id='tunnel-address'):
                        yield RadioButton('Public', id='tunnel-public')
                        yield RadioButton('Private', id='tunnel-private')
                    yield Label('User')
                    yield Input(placeholder='SSH username', id='tunnel-user')
                    yield Static('', id='tunnel-error', markup=False)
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
        self.keys = keys
        self.query_one('#tunnel-instance', Select).disabled = False
        self.query_one('#tunnel-key', Select).set_options([('Default keys / SSH agent', ''), *((key, key) for key in keys)])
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

    def on_select_changed(self, event: Select.Changed):
        event.stop()
        if event.select.id != 'tunnel-instance':
            return
        self.tunnel_generation += 1
        instance = self.tunnel_instances.get(str(event.value))
        self.query_one('#tunnel-settings').display = instance is not None
        self.query_one('#tunnel-error', Static).update('')
        self.query_one('#custom-error', Static).update('')
        if instance is None:
            self.query_one('#custom-connect', Button).disabled = self.query_one('#custom-user', Input).disabled
            return
        key_name = instance.get('KeyName')
        self.query_one('#tunnel-key', Select).value = next(
            (key for key in self.keys if key_name in (Path(key).name, Path(key).stem)),
            '',
        )
        public = instance.get('PublicIpAddress', '')
        private = instance.get('PrivateIpAddress', '')
        for kind, ip in (('public', public), ('private', private)):
            button = self.query_one(f'#tunnel-{kind}', RadioButton)
            button.label = f'{kind.title()}: {ip or "unavailable"}'
            button.disabled = not ip
        if public or private:
            self.query_one('#tunnel-public' if public else '#tunnel-private', RadioButton).value = True
        user_input = self.query_one('#tunnel-user', Input)
        user_input.value = ''
        user_input.placeholder = 'Detecting username…'
        user_input.disabled = True
        self.query_one('#custom-connect', Button).disabled = True
        self.load_tunnel_user(instance, self.tunnel_generation)

    @work(thread=True, exit_on_error=False, group='tunnel-user')
    def load_tunnel_user(self, instance: 'InstanceTypeDef', generation: int):
        error = ''
        try:
            user = guess_ec2_user(self.ec2, instance)
        except (BotoCoreError, ClientError):
            user = ''
            error = 'Could not detect the username. Enter the tunnel SSH user.'
        self.app.call_from_thread(self.set_tunnel_user, generation, user, error)

    def set_tunnel_user(self, generation: int, user: str, error: str):
        if not self.is_mounted or generation != self.tunnel_generation:
            return
        user_input = self.query_one('#tunnel-user', Input)
        user_input.value = user
        user_input.placeholder = 'SSH username'
        user_input.disabled = False
        self.query_one('#tunnel-error', Static).update(error)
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
        tunnel = None
        if instance := self.tunnel_instances.get(str(self.query_one('#tunnel-instance', Select).value)):
            tunnel_user_input = self.query_one('#tunnel-user', Input)
            tunnel_user = tunnel_user_input.value.strip()
            if not tunnel_user or any(char.isspace() for char in tunnel_user):
                error.update('Enter a tunnel SSH username without spaces.')
                tunnel_user_input.focus()
                return
            tunnel_address = self.query_one('#tunnel-address', RadioSet).pressed_button
            tunnel_ip = instance.get(
                'PublicIpAddress' if tunnel_address and tunnel_address.id == 'tunnel-public' else 'PrivateIpAddress',
                '',
            )
            if not tunnel_ip:
                error.update('The tunnel instance has no available IP address.')
                return
            tunnel_key = self.query_one('#tunnel-key', Select).value
            tunnel = Target(
                instance_id=instance.get('InstanceId', ''),
                ip=tunnel_ip,
                user=tunnel_user,
                aliases=(ec2_name(instance),),
                key_file=tunnel_key if isinstance(tunnel_key, str) and tunnel_key else None,
                ssh_only=True,
            )
        self.dismiss(
            Target(
                instance_id=self.instance.get('InstanceId', ''),
                ip=ip,
                user=user,
                key_file=key if isinstance(key, str) and key else None,
                ssh_only=True,
                tunnel=tunnel,
            ),
        )
