import asyncio
import shlex
from unittest import mock

import pytest
from click.testing import CliRunner
from rich.console import Console
from textual import events
from textual.app import App
from textual.widgets import OptionList, RichLog, Static, TabbedContent

from aws_ssh_utils import connection
from aws_ssh_utils.cli_utils import render_attempts
from aws_ssh_utils.commands.app import ContextMenu, ShellPane, SSHApp
from aws_ssh_utils.commands.app import app as app_command
from aws_ssh_utils.commands.healthcheck import healthcheck
from aws_ssh_utils.connection import Attempt, Connection, Environment, Target, connect
from aws_ssh_utils.emr_utils import group_role, group_sort_key
from aws_ssh_utils.ssh import cli
from aws_ssh_utils.terminal import ShellStatus, Terminal, key_to_input, pyte_color

TARGET = Target(instance_id='i-123', ip='10.0.0.1', user='ec2-user', key_name='my-key', opkssh_provider='issuer,client')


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
    [pytest.param(0, '10.0.0.1', id='private'), pytest.param(1, '1.2.3.4', id='public')],
)
def test_ec2_right_click_menu_connects_via_chosen_ip(menu_index, expected_ip):
    """Right click opens the menu instead of connecting; the chosen entry picks the IP."""
    app = SSHApp(mock.Mock(), mock.Mock(), Environment(False, False), 100)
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
                assert open_shell.call_args.args[1]().ip == expected_ip

    asyncio.run(run())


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
