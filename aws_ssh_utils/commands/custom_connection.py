"""Custom SSH connection form for an EC2 instance."""

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Literal

from botocore.exceptions import BotoCoreError, ClientError
from rich.spinner import Spinner
from rich.text import Text
from textual import work
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, Label, RadioButton, RadioSet, Select, Static

from aws_ssh_utils.config import ConfigError, ConnectionSettings, ConnectionStore
from aws_ssh_utils.connection import Target, list_ssh_key_files
from aws_ssh_utils.ec2_utils import ec2_name, ec2_name_tag, guess_ec2_user

if TYPE_CHECKING:
    from mypy_boto3_ec2 import EC2Client
    from mypy_boto3_ec2.type_defs import InstanceTypeDef
    from textual.timer import Timer


class SaveConnectionAs(ModalScreen[Literal['instance_id', 'name'] | None]):
    """Choose which future instances should reuse the connection settings."""

    DEFAULT_CSS = """
    SaveConnectionAs { align: center middle; }
    SaveConnectionAs > Vertical {
        width: 66;
        max-width: 95%;
        height: auto;
        max-height: 95%;
        overflow-y: auto;
        padding: 1 2;
        border: round $accent;
        background: $surface;
    }
    SaveConnectionAs Static { height: auto; margin-bottom: 1; }
    SaveConnectionAs Horizontal { height: auto; align-horizontal: right; }
    SaveConnectionAs Button { width: auto; margin-left: 1; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [Binding('escape', 'cancel', 'Back')]

    def __init__(self, instance: 'InstanceTypeDef'):
        super().__init__()
        self.instance = instance

    def compose(self) -> ComposeResult:
        name = ec2_name_tag(self.instance)
        with Vertical():
            yield Static('Save connection settings', markup=False)
            yield Static(f'Instance ID: {self.instance.get("InstanceId", "")}\nName: {name or "No Name tag"}', markup=False)
            yield Static(
                'Save by name to reuse these settings for every instance with this exact Name tag in this AWS account and region, '
                'including replacement instances.\n\nPress Escape to go back.',
                markup=False,
            )
            with Horizontal():
                yield Button('Save by instance ID', variant='primary', id='save-instance-id')
                yield Button('Save by name', variant='success', id='save-name', disabled=name is None)

    def action_cancel(self):
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed):
        event.stop()
        self.dismiss('name' if event.button.id == 'save-name' else 'instance_id')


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
    CustomConnection > Vertical > Horizontal { height: auto; margin-top: 1; align-horizontal: right; }
    CustomConnection Button { margin-left: 1; }
    CustomConnection #custom-error { color: $error; height: auto; }
    CustomConnection #custom-loading { dock: bottom; height: 1; color: $text-muted; display: none; }
    CustomConnection #tunnel-group { height: auto; border: round $border; padding: 0 1; margin-top: 1; }
    CustomConnection #tunnel-settings { height: auto; display: none; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [Binding('escape', 'cancel', 'Cancel')]

    def __init__(
        self,
        ec2: 'EC2Client',
        instance: 'InstanceTypeDef',
        instances: 'list[InstanceTypeDef] | None' = None,
        *,
        config: ConnectionStore | None = None,
    ):
        super().__init__()
        self.ec2 = ec2
        self.instance = instance
        self.config = config if config is not None else ConnectionStore()
        self.saved: ConnectionSettings | None = None
        self.tunnel_instances = {
            instance_id: i
            for i in (instances or [])
            if (instance_id := i.get('InstanceId')) and instance_id != instance.get('InstanceId')
        }
        self.keys: list[str] = []
        self.tunnel_generation = 0
        self.defaults_ready = False
        self.discovered_keys: list[str] | None = None
        self.detected_user: str | None = None
        self.defaults_error = ''
        self.loading_tasks: set[str] = set()
        self.loading_timer: Timer | None = None

    def compose(self) -> ComposeResult:
        private = self.instance.get('PrivateIpAddress', '')
        public = self.instance.get('PublicIpAddress', '')
        tunnel_options: list[tuple[Text | str, str]] = [('No tunnel', '')]
        for instance_id, instance in sorted(self.tunnel_instances.items(), key=lambda pair: ec2_name(pair[1]).casefold()):
            addresses = ' / '.join(ip for field in ('PublicIpAddress', 'PrivateIpAddress') if (ip := instance.get(field)))
            tunnel_options.append((Text(f'{ec2_name(instance)} — {instance_id} — {addresses}'), instance_id))
        self.tunnel_options = tunnel_options
        with Vertical():
            yield Static(f'Custom SSH options — {ec2_name(self.instance)}', markup=False)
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
            with Horizontal(id='custom-saved-actions'):
                yield Button('Delete', variant='error', id='custom-delete', disabled=True)
                yield Button('Save', variant='success', id='custom-save', disabled=True)
            with Horizontal():
                yield Button('Cancel', id='custom-cancel')
                yield Button('Connect', variant='primary', id='custom-connect', disabled=True)
            yield Static(Spinner('dots', text='Loading config'), id='custom-loading')

    def on_mount(self):
        self.set_loading_task('config', True)
        self.load_defaults()

    def on_unmount(self):
        if self.loading_timer is not None:
            self.loading_timer.stop()

    def set_loading_task(self, task: str, loading: bool):
        if loading:
            self.loading_tasks.add(task)
        else:
            self.loading_tasks.discard(task)
        status = self.query_one('#custom-loading', Static)
        if self.loading_tasks:
            if self.loading_timer is None and not status.display:
                self.loading_timer = self.set_timer(0.15, self.show_loading)
        else:
            if self.loading_timer is not None:
                self.loading_timer.stop()
                self.loading_timer = None
            status.display = False
            status.auto_refresh = None

    def show_loading(self):
        self.loading_timer = None
        if self.is_mounted and self.loading_tasks:
            status = self.query_one('#custom-loading', Static)
            status.display = True
            status.auto_refresh = 1 / 12

    @work(thread=True, exit_on_error=False)
    def load_defaults(self):
        error = ''
        saved = None
        try:
            saved = self.config.get(self.instance.get('InstanceId', ''), ec2_name_tag(self.instance))
        except ConfigError as exc:
            error = str(exc)
        self.app.call_from_thread(self.begin_defaults, saved, error)

    def begin_defaults(self, saved: ConnectionSettings | None, error: str):
        if not self.is_mounted:
            return
        self.defaults_error = error
        self.set_loading_task('keys', True)
        if saved is not None:
            # Saved paths and usernames are usable without scanning ~/.ssh or calling AWS.
            self.set_defaults([], saved.user, error, saved)
        else:
            self.set_loading_task('user', True)
            self.load_user()
        self.load_keys()
        self.set_loading_task('config', False)

    @work(thread=True, exit_on_error=False)
    def load_keys(self):
        error = ''
        try:
            keys = list_ssh_key_files()
        except OSError:
            keys = []
            error = 'Could not discover SSH keys. Use default keys or a saved key.'
        self.app.call_from_thread(self.set_discovered_keys, keys, error)

    @work(thread=True, exit_on_error=False)
    def load_user(self):
        error = ''
        try:
            user = guess_ec2_user(self.ec2, self.instance)
        except (BotoCoreError, ClientError):
            user = ''
            error = 'Could not detect the username. Enter the SSH user.'
        self.app.call_from_thread(self.set_detected_user, user, error)

    def set_discovered_keys(self, keys: list[str], error: str):
        if not self.is_mounted:
            return
        self.discovered_keys = keys
        self.defaults_error = self.defaults_error or error
        self.set_loading_task('keys', False)
        if not self.defaults_ready:
            self.apply_detected_defaults()
            return
        # Late discovery must not reset saved settings or edits made while it was running.
        self.keys = list(dict.fromkeys([*keys, *self.keys]))
        for selector in ('#custom-key', '#tunnel-key'):
            select = self.query_one(selector, Select)
            value = select.value
            select.set_options([('Default keys / SSH agent', ''), *((key, key) for key in self.keys)])
            select.value = value
        if error:
            self.query_one('#custom-error', Static).update(self.defaults_error)

    def set_detected_user(self, user: str, error: str):
        if not self.is_mounted:
            return
        self.detected_user = user
        self.defaults_error = self.defaults_error or error
        self.set_loading_task('user', False)
        self.apply_detected_defaults()

    def apply_detected_defaults(self):
        if not self.defaults_ready and self.discovered_keys is not None and self.detected_user is not None:
            self.set_defaults(self.discovered_keys, self.detected_user, self.defaults_error)

    def set_defaults(self, keys: list[str], user: str, error: str, saved: ConnectionSettings | None = None):
        if not self.is_mounted:
            return
        self.defaults_ready = True
        self.set_loading_task('config', False)
        self.set_saved(saved)
        # Keep explicit paths selectable even when discovery cannot find them on this machine.
        keys = list(keys)
        for settings in (saved, saved.tunnel if saved else None):
            if settings and settings.key_file and settings.key_file not in keys:
                keys.append(settings.key_file)
        self.keys = keys
        self.query_one('#tunnel-instance', Select).disabled = False
        self.query_one('#tunnel-key', Select).set_options([('Default keys / SSH agent', ''), *((key, key) for key in keys)])
        select = self.query_one('#custom-key', Select)
        select.set_options([('Default keys / SSH agent', ''), *((key, key) for key in keys)])
        key_name = self.instance.get('KeyName')
        select.value = next((key for key in keys if key_name in (Path(key).name, Path(key).stem)), '')
        if saved is not None:
            select.value = saved.key_file or ''
            self.query_one(f'#{saved.address}', RadioButton).value = True
        select.disabled = False
        user_input = self.query_one('#custom-user', Input)
        user_input.value = user
        user_input.placeholder = 'SSH username'
        user_input.disabled = False
        self.query_one('#custom-error', Static).update(error)
        self.set_connect_disabled(False)
        if saved and saved.tunnel:
            tunnel_select = self.query_one('#tunnel-instance', Select)
            if saved.tunnel.instance_id not in self.tunnel_instances:
                tunnel_select.set_options(
                    [
                        *self.tunnel_options,
                        (f'{saved.tunnel.instance_id} (unavailable)', saved.tunnel.instance_id),
                    ],
                )
            tunnel_select.value = saved.tunnel.instance_id

    def set_saved(self, saved: ConnectionSettings | None):
        self.saved = saved
        button = self.query_one('#custom-delete', Button)
        button.disabled = saved is None
        button.tooltip = (
            f'Delete shared settings for all instances named {saved.name} in this account and region.'
            if saved and saved.name
            else f'Delete saved settings for {saved.instance_id}.'
            if saved
            else 'No saved settings to delete.'
        )

    def set_connect_disabled(self, disabled: bool):
        for selector in ('#custom-connect', '#custom-save'):
            self.query_one(selector, Button).disabled = disabled

    def on_select_changed(self, event: Select.Changed):
        event.stop()
        if event.select.id != 'tunnel-instance':
            return
        self.tunnel_generation += 1
        self.set_loading_task('tunnel', False)
        instance = self.tunnel_instances.get(str(event.value))
        self.query_one('#tunnel-settings').display = instance is not None
        self.query_one('#tunnel-error', Static).update('')
        self.query_one('#custom-error', Static).update('')
        if instance is None:
            if event.value:
                self.query_one('#custom-error', Static).update(
                    'The saved tunnel instance is unavailable. Select another tunnel or No tunnel.',
                )
            self.set_connect_disabled(self.query_one('#custom-user', Input).disabled)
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
        self.set_connect_disabled(True)
        self.set_loading_task('tunnel', True)
        saved_tunnel = self.saved.tunnel if self.saved else None
        if saved_tunnel and saved_tunnel.instance_id == instance.get('InstanceId'):
            self.query_one('#tunnel-key', Select).value = saved_tunnel.key_file or ''
            self.query_one(f'#tunnel-{saved_tunnel.address}', RadioButton).value = True
            self.set_tunnel_user(self.tunnel_generation, saved_tunnel.user, '')
        else:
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
        self.set_loading_task('tunnel', False)
        user_input = self.query_one('#tunnel-user', Input)
        user_input.value = user
        user_input.placeholder = 'SSH username'
        user_input.disabled = False
        self.query_one('#tunnel-error', Static).update(error)
        self.set_connect_disabled(False)

    def on_input_changed(self, event: Input.Changed):
        event.stop()

    def action_cancel(self):
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed):
        event.stop()
        if event.button.id == 'custom-cancel':
            self.action_cancel()
            return
        if event.button.id == 'custom-delete':
            if self.saved is not None:
                try:
                    self.config.delete(self.saved)
                    self.set_saved(self.config.get(self.instance.get('InstanceId', ''), ec2_name_tag(self.instance)))
                except (ConfigError, OSError) as exc:
                    self.query_one('#custom-error', Static).update(str(exc))
                    return
                self.query_one('#custom-error', Static).update('')
                self.notify('Saved connection settings deleted.')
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
        tunnel_settings = None
        tunnel_id = str(self.query_one('#tunnel-instance', Select).value)
        if tunnel_id and tunnel_id not in self.tunnel_instances:
            error.update('The saved tunnel instance is unavailable. Select another tunnel or No tunnel.')
            return
        if instance := self.tunnel_instances.get(tunnel_id):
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
            tunnel_settings = ConnectionSettings(
                instance_id=tunnel.instance_id,
                user=tunnel.user,
                address='public' if tunnel_address and tunnel_address.id == 'tunnel-public' else 'private',
                key_file=tunnel.key_file,
            )
        target = Target(
            instance_id=self.instance.get('InstanceId', ''),
            ip=ip,
            user=user,
            key_file=key if isinstance(key, str) and key else None,
            ssh_only=True,
            tunnel=tunnel,
        )
        if event.button.id == 'custom-save':
            settings = ConnectionSettings(
                instance_id=self.instance.get('InstanceId', ''),
                user=user,
                address='public' if address and address.id == 'public' else 'private',
                key_file=key if isinstance(key, str) and key else None,
                tunnel=tunnel_settings,
            )

            def on_save_as(choice: Literal['instance_id', 'name'] | None):
                if choice is None:
                    return
                selected = replace(settings, instance_id=None, name=ec2_name_tag(self.instance)) if choice == 'name' else settings
                try:
                    self.config.save(selected, replace_instance_id=target.instance_id if choice == 'name' else None)
                except (ConfigError, OSError) as exc:
                    error.update(str(exc))
                    return
                self.set_saved(selected)
                error.update('')
                self.notify('Connection settings saved.')

            self.app.push_screen(SaveConnectionAs(self.instance), on_save_as)
        else:
            self.dismiss(target)
