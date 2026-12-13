import asyncio
import shlex
from dataclasses import replace
from unittest import mock

import pytest
from click.testing import CliRunner
from rich.console import Console
from textual import events
from textual._xterm_parser import XTermParser
from textual.app import App
from textual.widgets import OptionList, RichLog, Static, TabbedContent

from aws_ssh_utils import connection
from aws_ssh_utils.cli_utils import render_attempts
from aws_ssh_utils.commands.app import ContextMenu, EMRNode, ShellPane, SSHApp
from aws_ssh_utils.commands.app import app as app_command
from aws_ssh_utils.commands.healthcheck import healthcheck
from aws_ssh_utils.config import ConnectionSettings, ConnectionStore
from aws_ssh_utils.connection import Attempt, Connection, Environment, Target, connect
from aws_ssh_utils.emr_utils import group_role, group_sort_key
from aws_ssh_utils.ssh import cli
from aws_ssh_utils.terminal import ShellStatus, Terminal, key_to_input, pyte_color

TARGET = Target(instance_id='i-123', ip='10.0.0.1', user='ec2-user', key_name='my-key', opkssh_provider='issuer,client')


@pytest.mark.parametrize(
    ('profile', 'account', 'region', 'expected_user'),
    [
        ('production', '123', 'eu-west-1', 'prod-user'),
        ('production-alias', '123', 'eu-west-1', 'prod-user'),
        ('production-west2', '123', 'eu-west-2', 'west2-user'),
        ('development', '456', 'eu-west-1', 'dev-user'),
    ],
)
def test_selected_profile_uses_resolved_account_and_region(profile, account, region, expected_user):
    for saved_account, saved_region, user in [
        ('123', 'eu-west-1', 'prod-user'),
        ('123', 'eu-west-2', 'west2-user'),
        ('456', 'eu-west-1', 'dev-user'),
    ]:
        ConnectionStore(account=saved_account, region=saved_region).save(ConnectionSettings(None, user, name='web'))
    session = mock.Mock(region_name=region)
    session.client.return_value.get_caller_identity.return_value = {'Account': account}
    with (
        mock.patch('aws_ssh_utils.commands.app.boto3.Session', return_value=session) as session_factory,
        mock.patch('aws_ssh_utils.commands.app.detect_environment', return_value=Environment(False, False)),
        mock.patch('aws_ssh_utils.commands.app.terminal_logging'),
        mock.patch('aws_ssh_utils.commands.app.SSHApp') as app_class,
    ):
        app_command.callback(profile=profile, region=None, scrollback=100)
    session_factory.assert_called_once_with(profile_name=profile, region_name=None)
    store = app_class.call_args.kwargs['config']
    assert store.account == account
    assert store.region == region
    assert store.get('i-test', 'web').user == expected_user
    app_class.return_value.run.assert_called_once()


@pytest.mark.parametrize('variable', ['AWS_PROFILE', 'AWS_DEFAULT_PROFILE', None])
def test_app_captures_environment_selected_profile_for_connection_commands(monkeypatch, variable):
    monkeypatch.delenv('AWS_PROFILE', raising=False)
    monkeypatch.delenv('AWS_DEFAULT_PROFILE', raising=False)
    if variable:
        monkeypatch.setenv(variable, 'inherited-profile')
    session = mock.Mock(region_name='eu-west-1', profile_name='inherited-profile' if variable else 'default')
    session.client.return_value.get_caller_identity.return_value = {'Account': '123'}
    with (
        mock.patch('aws_ssh_utils.commands.app.boto3.Session', return_value=session),
        mock.patch('aws_ssh_utils.commands.app.detect_environment') as detect,
        mock.patch('aws_ssh_utils.commands.app.terminal_logging'),
        mock.patch('aws_ssh_utils.commands.app.SSHApp'),
    ):
        app_command.callback(profile=None, region=None, scrollback=100)
    detect.assert_called_once_with('inherited-profile' if variable else None, 'eu-west-1')


@pytest.mark.parametrize('by_name', [False, True])
@pytest.mark.parametrize('sidebar', ['ec2', 'emr'])
def test_sidebar_uses_saved_connection_for_selected_instance(by_name, sidebar):
    app = SSHApp(mock.Mock(), mock.Mock(), Environment(False, False), 100)
    saved = ConnectionSettings(None if by_name else 'i-123', 'admin', 'public', name='web' if by_name else None)
    app.config.save(saved)
    app.ec2_instances = [
        {'InstanceId': 'i-123', 'PublicIpAddress': '1.2.3.4', 'Tags': [{'Key': 'Name', 'Value': 'web'}]},
        {'InstanceId': 'i-456', 'PublicIpAddress': '5.6.7.8', 'Tags': [{'Key': 'Name', 'Value': 'web'}]},
    ]
    event = mock.Mock()
    event.node.data = EMRNode('j-cluster', 'Core', {'Ec2InstanceId': 'i-123', 'PrivateIpAddress': '10.0.0.1'})
    with mock.patch.object(app, 'open_shell') as open_shell:
        if sidebar == 'emr':
            app.on_tree_node_selected(event)
        else:
            app.open_ec2_shell(app.ec2_instances[0])
    assert open_shell.call_args.args[1]() == saved.resolve(app.ec2_instances, 'i-123')


def test_invalid_config_reports_error_without_starting_automatic_connection():
    app = SSHApp(mock.Mock(), mock.Mock(), Environment(False, False), 100)
    app.config.path.write_text('[invalid', encoding='utf-8')
    with mock.patch.object(app, 'notify') as notify, mock.patch.object(app, 'open_shell') as open_shell:
        app.open_ec2_shell({'InstanceId': 'i-123', 'PrivateIpAddress': '10.0.0.1'})
    open_shell.assert_not_called()
    assert notify.call_args.kwargs['severity'] == 'error'


@pytest.mark.parametrize('choose', [True, False])
@pytest.mark.parametrize('mouse_source', ['pilot', 'terminal', 'terminal-batched'])
def test_shell_tab_context_menu_copies_clicked_tabs_successful_command(choose, mouse_source):
    app = SSHApp(mock.Mock(), mock.Mock(), Environment(True, False, 'prod', 'eu-west-1'), 100)
    app.animation_level = 'none'
    command = 'aws ssm start-session --target i-123 --profile prod --region eu-west-1'

    async def run():
        with (
            mock.patch.object(app, 'load_ec2'),
            mock.patch.object(app, 'load_emr'),
            mock.patch.object(ShellPane, 'connect'),
            mock.patch.object(Terminal, 'read_channel'),
            mock.patch.object(app, 'copy_to_clipboard', wraps=app.copy_to_clipboard) as copy,
        ):
            async with app.run_test(size=(140, 40)) as pilot:
                app.open_shell('First', lambda: TARGET)
                await pilot.pause()
                pane = app.query_one(ShellPane)
                pane.set_attempts(
                    [
                        Attempt('SSH config', 'ssh wrong-host', mock.Mock(), state='failed'),
                        Attempt('AWS SSM', command, mock.Mock(), state='connected'),
                        Attempt('default key', 'ssh other-host', mock.Mock()),
                    ],
                )
                await pane.attach('AWS SSM', Terminal(mock.Mock(), mock.Mock()))
                app.open_shell('Second', lambda: TARGET)
                await pilot.pause()
                shells = app.query_one('#shells', TabbedContent)
                shells.active = 'shell-1'
                await pilot.pause()
                assert shells.active == 'shell-1'

                tab = shells.get_tab(pane)
                if mouse_source.startswith('terminal'):
                    # The real terminal parser supplies coordinates, not a widget.
                    # Feed press and release through the app's input dispatch too.
                    parser = XTermParser()
                    x, y = tab.region.offset
                    for suffix in ('M', 'm'):
                        for event in parser.feed(f'\x1b[<2;{x + 1};{y + 1}{suffix}'):
                            assert event.widget is None
                            app.post_message(event)
                        if mouse_source == 'terminal':
                            await pilot.pause()
                else:
                    # The menu opens on MouseDown, before the tab can activate.
                    await pilot.mouse_down(tab, button=3)
                await pilot.pause()
                assert isinstance(app.screen, ContextMenu)
                assert shells.active == 'shell-1'
                menu = app.screen.query_one(OptionList)
                option = menu.get_option_at_index(0)
                assert option.prompt == 'Copy connection command'
                assert not option.disabled
                assert app.focused is menu
                if choose:
                    await pilot.click(menu, offset=(2, 1))
                else:
                    await pilot.press('escape')
                await pilot.pause()
                assert not isinstance(app.screen, ContextMenu)
                if choose:
                    copy.assert_called_once_with(command)
                    assert app.clipboard == command
                else:
                    copy.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize('state', ['pending', 'connecting', 'failed', 'skipped'])
def test_shell_tab_copy_disabled_without_successful_connection(state):
    app = SSHApp(mock.Mock(), mock.Mock(), Environment(False, False), 100)
    app.animation_level = 'none'

    async def run():
        with (
            mock.patch.object(app, 'load_ec2'),
            mock.patch.object(app, 'load_emr'),
            mock.patch.object(ShellPane, 'connect'),
        ):
            async with app.run_test(size=(140, 40)) as pilot:
                app.open_shell('First', lambda: TARGET)
                await pilot.pause()
                pane = app.query_one(ShellPane)
                pane.set_attempts([Attempt('SSH', 'ssh example', mock.Mock(), state=state)])
                await pilot.mouse_down(app.query_one('#shells', TabbedContent).get_tab(pane), button=3)
                await pilot.pause()
                assert isinstance(app.screen, ContextMenu)
                assert app.screen.query_one(OptionList).get_option_at_index(0).disabled
                await pilot.press('enter', 'escape')
                assert app.clipboard == ''

    asyncio.run(run())


@pytest.mark.parametrize('strategy', ['ssm', 'key', 'default', 'config', 'opkssh', 'tunnel'])
def test_shell_command_preserves_successful_strategy_settings(strategy):
    target = Target('i-123', '10.0.0.1', 'ubuntu')
    env = Environment(strategy == 'ssm', strategy == 'opkssh', 'production', 'eu-west-1')
    if strategy in ('key', 'tunnel'):
        target = replace(target, key_file='/keys/my key.pem', ssh_only=True)
    if strategy == 'tunnel':
        target = replace(target, tunnel=Target('i-jump', '1.2.3.4', 'admin', key_file='/keys/jump key.pem'))
    if strategy == 'opkssh':
        target = replace(target, opkssh_provider='issuer,client')
    pane = ShellPane('Test', lambda: target, env, 100)
    snapshots = []
    with (
        mock.patch.object(connection, 'find_ssh_config', return_value=('my-alias', {}) if strategy == 'config' else None),
        mock.patch.object(connection, 'find_ssh_key_file', return_value=None),
        mock.patch.object(connection, 'open_ssh'),
        mock.patch.object(connection, 'open_with_config'),
        mock.patch.object(connection, 'open_tunnel'),
        mock.patch.object(connection, 'opkssh_login', return_value=str(connection.opkssh_key_path('issuer,client'))),
        mock.patch.object(connection.SSMSession, 'open'),
    ):
        assert connect(target, env, mock.Mock(), mock.Mock(), snapshots.append) is not None
    pane.attempts = snapshots[-1]
    args = shlex.split(pane.connection_command)
    if strategy == 'ssm':
        assert args == [
            'aws',
            'ssm',
            'start-session',
            '--target',
            'i-123',
            '--profile',
            'production',
            '--region',
            'eu-west-1',
        ]
    elif strategy == 'config':
        # Paramiko defaults to the detected username when the alias omits User.
        assert args == ['ssh', '-l', 'ubuntu', 'my-alias']
    elif strategy == 'default':
        assert args == ['ssh', 'ubuntu@10.0.0.1']
    elif strategy == 'key':
        assert args == ['ssh', '-o', 'IdentitiesOnly=yes', '-i', '/keys/my key.pem', 'ubuntu@10.0.0.1']
    elif strategy == 'opkssh':
        key = str(connection.opkssh_key_path('issuer,client'))
        assert args == [
            'opkssh',
            'login',
            '--provider',
            'issuer,client',
            '-i',
            key,
            '&&',
            'ssh',
            '-o',
            'IdentitiesOnly=yes',
            '-i',
            key,
            'ubuntu@10.0.0.1',
        ]
    else:
        assert args[:2] == ['ssh', '-o']
        assert shlex.split(args[2].removeprefix('ProxyCommand=')) == [
            'ssh',
            '-o',
            'IdentitiesOnly=yes',
            '-i',
            '/keys/jump key.pem',
            '-W',
            '%h:%p',
            'admin@1.2.3.4',
        ]
        assert args[3:] == ['-o', 'IdentitiesOnly=yes', '-i', '/keys/my key.pem', 'ubuntu@10.0.0.1']


@pytest.mark.parametrize('paste_after_dialog', [False, True])
def test_switching_shell_tabs_restores_keyboard_input(paste_after_dialog):
    app = SSHApp(mock.Mock(), mock.Mock(), Environment(False, False), 100)
    channels = [mock.Mock(), mock.Mock()]

    async def run():
        with (
            mock.patch.object(app, 'load_ec2'),
            mock.patch.object(app, 'load_emr'),
            mock.patch.object(ShellPane, 'connect'),
            mock.patch.object(Terminal, 'read_channel'),
        ):
            async with app.run_test(size=(140, 40)) as pilot:
                for index, channel in enumerate(channels):
                    channel.send.side_effect = len
                    app.open_shell(str(index), lambda: TARGET)
                    await pilot.pause()
                    pane = app.query_one(f'#shell-{index}', ShellPane)
                    await pane.attach('SSH', Terminal(mock.Mock(), channel))
                    await pilot.pause()

                shells = app.query_one('#shells', TabbedContent)
                for index in (0, 1, 0):
                    shells.active = f'shell-{index}'
                    await pilot.pause()
                    terminal = shells.active_pane.query_one(Terminal)
                    assert app.focused is terminal
                    channels[index].send.reset_mock()
                    if paste_after_dialog:
                        app.post_message(events.AppBlur())
                        await pilot.pause()
                        app.post_message(events.Paste('x'))
                        await pilot.pause()
                    else:
                        await pilot.press('x')
                    channels[index].send.assert_called_once_with(b'x')

    asyncio.run(run())


@pytest.mark.parametrize(
    ('menu_index', 'expected_ip'),
    [pytest.param(1, '10.0.0.1', id='private'), pytest.param(2, '1.2.3.4', id='public')],
)
def test_ec2_right_click_menu_connects_via_chosen_ip(menu_index, expected_ip):
    """Right click opens the menu instead of connecting; the chosen entry picks the IP."""
    app = SSHApp(mock.Mock(), mock.Mock(), Environment(True, False), 100)
    instance = {'InstanceId': 'i-123', 'PrivateIpAddress': '10.0.0.1', 'PublicIpAddress': '1.2.3.4'}

    async def run():
        with (
            mock.patch.object(app, 'load_ec2'),
            mock.patch.object(app, 'load_emr'),
            mock.patch.object(app, 'open_shell') as open_shell,
            mock.patch('aws_ssh_utils.commands.app.ec2_target', return_value=TARGET),
        ):
            async with app.run_test(size=(140, 40)) as pilot:
                app.set_ec2_instances([instance])
                await pilot.pause()
                await pilot.click('#ec2-list', offset=(2, 1), button=3)
                await pilot.pause()
                assert isinstance(app.screen, ContextMenu)
                open_shell.assert_not_called()

                await pilot.click(app.screen.query_one(OptionList), offset=(2, 1 + menu_index))
                await pilot.pause()
                assert not isinstance(app.screen, ContextMenu)
                target = open_shell.call_args.args[1]()
                assert target.ip == expected_ip
                with (
                    mock.patch.object(connection, 'find_ssh_config', return_value=None),
                    mock.patch.object(connection, 'find_ssh_key_file', return_value='/keys/my-key.pem'),
                    mock.patch.object(connection, 'open_ssh') as ssh,
                    mock.patch.object(connection.SSMSession, 'open') as ssm,
                ):
                    result = connect(target, app.env, lambda _: None, lambda: None, lambda _: None)
                assert result == Connection(ssh.return_value, 'my-key')
                ssh.assert_called_once_with(
                    expected_ip,
                    'ec2-user',
                    ['/keys/my-key.pem'],
                    use_defaults=False,
                    confirm_host_key=None,
                )
                ssm.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize('invalid_config', [False, True])
def test_ssm_context_menu_bypasses_saved_settings(invalid_config):
    app = SSHApp(mock.Mock(), mock.Mock(), Environment(True, False), 100)
    instance = {'InstanceId': 'i-123', 'Tags': [{'Key': 'Name', 'Value': 'web'}]}
    app.config.save(ConnectionSettings(None, 'admin', 'public', name='web'))
    if invalid_config:
        app.config.path.write_text('[invalid', encoding='utf-8')
    original_config = app.config.path.read_bytes()

    async def run():
        with (
            mock.patch.object(app, 'load_ec2'),
            mock.patch.object(app, 'load_emr'),
            mock.patch.object(app, 'open_shell') as open_shell,
            mock.patch.object(app.config, 'get') as load_saved,
            mock.patch('aws_ssh_utils.commands.app.ec2_target') as automatic_target,
        ):
            async with app.run_test(size=(140, 40)) as pilot:
                app.set_ec2_instances([instance])
                await pilot.pause()
                await pilot.click('#ec2-list', offset=(2, 1), button=3)
                menu = app.screen.query_one(OptionList)
                assert menu.get_option_at_index(0).prompt == 'Connect via SSM'
                open_shell.assert_not_called()
                await pilot.click(menu, offset=(2, 1))
                await pilot.pause()
                assert not isinstance(app.screen, ContextMenu)
                open_shell.assert_called_once()
                title, resolve = open_shell.call_args.args
                assert title == 'web (SSM)'
                assert resolve() == Target(instance_id='i-123', ip='', user='', ssm_only=True)
                load_saved.assert_not_called()
                automatic_target.assert_not_called()

    asyncio.run(run())
    assert app.config.path.read_bytes() == original_config


@pytest.mark.parametrize(
    ('vpc_names', 'public_ip', 'expected'),
    [
        pytest.param(
            {'vpc-1': 'main'},
            '1.2.3.4',
            ['web', '\uf4bc    t3.micro', 'VPC: main', '\uf456    10.0.0.1', '\U000f01e7    1.2.3.4'],
            id='all-fields',
        ),
        pytest.param(
            {},
            None,
            ['web', '\uf4bc    t3.micro', 'VPC: vpc-1', '\uf456    10.0.0.1'],
            id='no-public-ip-or-vpc-name',
        ),
    ],
)
def test_ec2_details_show_highlighted_instance(vpc_names, public_ip, expected):
    """Details follow the highlight and clear when the list is filtered."""
    app = SSHApp(mock.Mock(), mock.Mock(), Environment(False, False), 100)
    instance = {
        'InstanceId': 'i-1',
        'Tags': [{'Key': 'Name', 'Value': 'web'}],
        'InstanceType': 't3.micro',
        'VpcId': 'vpc-1',
        'PrivateIpAddress': '10.0.0.1',
    }
    if public_ip:
        instance['PublicIpAddress'] = public_ip

    async def run():
        with mock.patch.object(app, 'load_ec2'), mock.patch.object(app, 'load_emr'):
            async with app.run_test(size=(140, 40)) as pilot:
                app.set_ec2_instances([instance], vpc_names)
                details = app.query_one('#ec2-details', Static)
                app.query_one('#ec2-list', OptionList).highlighted = 0
                await pilot.pause()
                console = Console(width=40, color_system=None)
                with console.capture() as capture:
                    console.print(details.content)
                assert [line.rstrip() for line in capture.get().splitlines()] == expected

                app.filter_ec2()
                await pilot.pause()
                assert str(details.content) == ''

    asyncio.run(run())


@pytest.mark.parametrize('via', ['SSH', 'tunnel through bastion'])
def test_shell_attach_stops_animation_and_updates_label_without_attempts(via):
    pane = ShellPane('Test shell', lambda: TARGET, Environment(False, False), 0, id='shell-test')
    terminal = Terminal(mock.Mock(), mock.Mock())

    class TestApp(App):
        def compose(self):
            with TabbedContent():
                yield pane

    async def run():
        with mock.patch.object(pane, 'connect'), mock.patch.object(terminal, 'read_channel'):
            async with TestApp().run_test():
                attempts = [Attempt('SSH', 'ssh example', mock.Mock(), state='connecting')]
                pane.set_attempts(attempts)
                assert str(pane.query_one('.attempts', Static).render()) == str(render_attempts(attempts))
                with mock.patch.object(pane.animation, 'stop', wraps=pane.animation.stop) as stop:
                    original_remove = RichLog.remove

                    def remove_log(log):
                        # The timer must stop before the first removal yields control.
                        stop.assert_called_once()
                        return original_remove(log)

                    with mock.patch.object(RichLog, 'remove', remove_log):
                        await pane.attach(via, terminal)

                assert pane.status == 'connected'
                assert not pane.query('.attempts')
                assert not pane.query(RichLog)
                assert pane.query_one(Terminal) is terminal
                assert pane.query_one(ShellStatus).via == via
                assert str(pane.query_one('.via', Static).content).startswith(f'Connected via {via} at ')
                pane.update_label()
                assert pane.query_ancestor(TabbedContent).get_tab(pane).label.plain == '● Test shell'

    asyncio.run(run())


def test_shell_open_failure_closes_connection():
    app = SSHApp(mock.Mock(), mock.Mock(), Environment(False, False), 100)
    client = mock.Mock()

    async def run():
        with (
            mock.patch.object(app, 'load_ec2'),
            mock.patch.object(app, 'load_emr'),
            mock.patch('aws_ssh_utils.commands.app.connect', return_value=Connection(client, 'tunnel through bastion')),
            mock.patch('aws_ssh_utils.commands.app.open_shell_channel', side_effect=OSError('shell denied')),
        ):
            async with app.run_test() as pilot:
                app.open_shell('Test (tunnel)', lambda: TARGET)
                await pilot.pause()
                await app.workers.wait_for_complete()
                assert app.query_one(ShellPane).status == 'failed'
                client.close.assert_called_once()

    asyncio.run(run())


@pytest.mark.parametrize('state', ['connected', 'failed', 'skipped'])
def test_ssm_only_never_tries_ssh(state):
    env = Environment(state != 'skipped', True, profile='prod', region='eu-west-1')
    target = replace(TARGET, ssm_only=True)
    progress = []
    with (
        mock.patch.object(connection, 'find_ssh_config') as ssh_config,
        mock.patch.object(connection, 'find_ssh_key_file') as find_key,
        mock.patch.object(connection, 'open_ssh') as open_ssh,
        mock.patch.object(connection.SSMSession, 'open') as open_ssm,
    ):
        if state == 'failed':
            open_ssm.side_effect = OSError('SSM denied')
        result = connect(target, env, on_output=lambda _: None, on_waiting=lambda: None, on_progress=progress.append)
        assert result == (Connection(open_ssm.return_value, 'AWS SSM') if state == 'connected' else None)
        if state == 'skipped':
            open_ssm.assert_not_called()
            assert progress[-1][0].detail == 'AWS CLI or session-manager-plugin not installed'
        else:
            open_ssm.assert_called_once_with(
                ['aws', 'ssm', 'start-session', '--target', 'i-123', '--profile', 'prod', '--region', 'eu-west-1'],
            )
        if state == 'failed':
            assert progress[-1][0].detail == 'SSM denied'
        assert [(a.via, a.state) for a in progress[-1]] == [('AWS SSM', state)]
        ssh_config.assert_not_called()
        find_key.assert_not_called()
        open_ssh.assert_not_called()


def test_connect_tries_every_strategy_in_order_and_reports_progress():
    """All strategies fail: every attempt is made in spec order and reported."""
    env = Environment(ssm_installed=True, opkssh_installed=True)
    calls = []
    progress = []

    def fail(hostname, username, key_files, **kwargs):
        calls.append((hostname, list(key_files), kwargs['use_defaults'], kwargs.get('sock') is not None))
        raise OSError('nope')

    with (
        mock.patch.object(connection, 'find_ssh_config', return_value=None),
        mock.patch.object(connection, 'find_ssh_key_file', return_value='/k/my-key.pem'),
        mock.patch.object(connection, 'valid_opkssh_key_file', return_value=None),
        mock.patch.object(connection, 'opkssh_login', return_value='/k/opkssh'),
        mock.patch.object(connection.SSMSession, 'open', side_effect=OSError('nope')) as open_ssm,
        mock.patch.object(connection, 'open_ssh', side_effect=fail),
    ):
        result = connect(TARGET, env, on_output=lambda _: None, on_waiting=lambda: None, on_progress=progress.append)

    assert calls == [
        ('10.0.0.1', ['/k/opkssh'], False, False),  # opkssh
        ('10.0.0.1', ['/k/my-key.pem'], False, False),  # EC2 key
        ('10.0.0.1', [], True, False),  # default keys
    ]
    assert result is None
    open_ssm.assert_called_once_with(['aws', 'ssm', 'start-session', '--target', 'i-123'])
    opkssh_key = shlex.quote(str(connection.opkssh_key_path('issuer,client')))
    assert progress[0][0].state == 'connecting'
    assert progress[1][0].state == 'failed'
    assert str(render_attempts(progress[-1])).splitlines() == [
        "❌ Failed to connect via AWS SSM - nope",
        "    aws ssm start-session --target i-123",
        "❌ Failed to connect via opkssh - nope",
        (
            f"    opkssh login --provider issuer,client -i {opkssh_key}"
            f" && ssh -o IdentitiesOnly=yes -i {opkssh_key} ec2-user@10.0.0.1"
        ),
        "❌ Failed to connect via my-key - nope",
        "    ssh -o IdentitiesOnly=yes -i /k/my-key.pem ec2-user@10.0.0.1",
        "❌ Failed to connect via default key - nope",
        "    ssh ec2-user@10.0.0.1",
    ]


def test_connect_stops_at_first_success_and_reports_missing_tools():
    """Missing tools are skipped, first working strategy wins."""
    env = Environment(ssm_installed=False, opkssh_installed=False)
    client = mock.Mock()
    progress = []
    with (
        mock.patch.object(connection, 'find_ssh_config', return_value=None),
        mock.patch.object(connection, 'find_ssh_key_file', return_value='/k/my-key.pem'),
        mock.patch.object(connection, 'valid_opkssh_key_file', return_value=None),
        mock.patch.object(connection, 'open_ssh', return_value=client) as open_ssh,
    ):
        result = connect(TARGET, env, on_output=lambda _: None, on_waiting=lambda: None, on_progress=progress.append)

    assert result == Connection(client, 'my-key')
    assert str(render_attempts(progress[-1])).splitlines() == [
        "  AWS CLI or session-manager-plugin not installed, skipping.",
        "  opkssh not installed, skipping.",
        "✓ Connected via my-key",
        "  default key",
    ]

    open_ssh.assert_called_once_with('10.0.0.1', 'ec2-user', ['/k/my-key.pem'], use_defaults=False, confirm_host_key=None)


@pytest.mark.parametrize(
    ('key', 'character', 'app_cursor', 'expected'),
    [
        pytest.param('a', 'a', False, 'a', id='printable'),
        pytest.param('ctrl+c', '\x03', False, '\x03', id='control'),
        pytest.param('ctrl+p', None, False, '\x10', id='control-without-character'),
        pytest.param('enter', '\r', False, '\r', id='enter'),
        pytest.param('up', None, False, '\x1b[A', id='arrow'),
        pytest.param('up', None, True, '\x1bOA', id='arrow-app-cursor'),
        pytest.param('delete', None, True, '\x1b[3~', id='delete-app-cursor'),
    ],
)
def test_key_to_input(key, character, app_cursor, expected):
    assert key_to_input(key, character, app_cursor) == expected


@pytest.mark.parametrize(
    ('name', 'expected'),
    [
        pytest.param('default', None, id='default'),
        pytest.param('brown', 'yellow', id='brown'),
        pytest.param('brightred', 'bright_red', id='bright'),
        pytest.param('ff00aa', '#ff00aa', id='hex'),
    ],
)
def test_pyte_color(name, expected):
    assert pyte_color(name) == expected


def test_emr_groups_sort_master_core_task():
    groups = ['Task - 2', 'Core Instance Group', 'Custom', 'MasterFleet', 'Task - 1']
    assert sorted(groups, key=group_sort_key) == ['MasterFleet', 'Core Instance Group', 'Task - 1', 'Task - 2', 'Custom']
    assert [group_role(g) for g in ('Primary', 'CORE', 'task')] == ['M', 'C', 'T']


@pytest.mark.parametrize(
    ('args', 'expected_params'),
    [
        pytest.param([], {'profile': None, 'region': None, 'scrollback': None}, id='no-args'),
        pytest.param(['--verbose'], {'profile': None, 'region': None, 'scrollback': None}, id='group-flag-only'),
        pytest.param(
            ['-p', 'prod', '-r', 'eu-west-1', '--scrollback', '50'],
            {'profile': 'prod', 'region': 'eu-west-1', 'scrollback': 50},
            id='app-options',
        ),
        pytest.param(['--quiet', 'app', '-p', 'prod'], {'profile': 'prod', 'region': None, 'scrollback': None}, id='explicit'),
    ],
)
def test_app_is_the_default_command(args, expected_params):
    with mock.patch.object(app_command, 'callback') as callback:
        result = CliRunner().invoke(cli, args)

    assert result.exit_code == 0, result.output
    callback.assert_called_once_with(**expected_params)


def test_other_commands_and_help_still_work():
    runner = CliRunner()
    assert 'Commands:' in runner.invoke(cli, ['--help']).output
    assert 'Usage: cli app' in runner.invoke(cli, ['-p', 'prod', '--help']).output
    assert 'No such command' in runner.invoke(cli, ['eec2']).output
    with mock.patch.object(healthcheck, 'callback') as callback:
        assert runner.invoke(cli, ['healthcheck']).exit_code == 0
    callback.assert_called_once()
