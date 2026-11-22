import asyncio
import shlex
from unittest import mock

import pytest
from botocore.exceptions import ClientError
from textual.widgets import Button, Input, OptionList, RadioButton, RadioSet, Select, Static

from aws_ssh_utils import connection
from aws_ssh_utils.commands.app import ContextMenu, SSHApp
from aws_ssh_utils.commands.custom_connection import CustomConnection
from aws_ssh_utils.connection import Environment, Target


@pytest.mark.parametrize('public', [False, True])
@pytest.mark.parametrize('tunnel', [False, True])
def test_custom_context_menu_connects_with_selected_settings(public, tunnel):
    app = SSHApp(mock.Mock(), mock.Mock(), Environment(True, True), 100)
    instance = {
        'InstanceId': 'i-test',
        'KeyName': 'detected',
        'PrivateIpAddress': '10.0.0.1',
        'PublicIpAddress': '1.2.3.4',
    }
    bastion = {
        'InstanceId': 'i-bastion',
        'Tags': [{'Key': 'Name', 'Value': 'bastion'}],
        'KeyName': 'other',
        'PrivateIpAddress': '10.0.0.2',
        'PublicIpAddress': '5.6.7.8',
    }

    async def run():
        with (
            mock.patch.object(app, 'load_ec2'),
            mock.patch.object(app, 'load_emr'),
            mock.patch.object(app, 'open_shell') as open_shell,
            mock.patch(
                'aws_ssh_utils.commands.custom_connection.list_ssh_key_files',
                return_value=[
                    '/keys/detected.pem',
                    '/keys/other.pem',
                ],
            ),
            mock.patch('aws_ssh_utils.commands.custom_connection.guess_ec2_user', return_value='ubuntu'),
        ):
            async with app.run_test(size=(140, 60)) as pilot:
                app.set_ec2_instances([instance, bastion])
                await pilot.pause()
                await pilot.click('#ec2-list', offset=(2, 1), button=3)
                assert isinstance(app.screen, ContextMenu)
                await pilot.click(app.screen.query_one(OptionList), offset=(2, 3))
                await app.workers.wait_for_complete()
                await pilot.pause()
                dialog = app.screen
                assert isinstance(dialog, CustomConnection)
                key = dialog.query_one('#custom-key', Select)
                assert key.value == '/keys/detected.pem'
                assert dialog.query_one('#custom-user', Input).value == 'ubuntu'
                # Exercise the dropdown's own OptionList without opening a shell.
                key.focus()
                await pilot.press('enter', 'down', 'enter')
                assert key.value == '/keys/other.pem'
                open_shell.assert_not_called()
                dialog.query_one('#custom-user', Input).value = 'admin'
                if public:
                    await pilot.click('#public')
                if tunnel:
                    select = dialog.query_one('#tunnel-instance', Select)
                    select.focus()
                    await pilot.press('enter', *'bastion', 'enter')
                    await app.workers.wait_for_complete()
                    await pilot.pause()
                    assert select.value == 'i-bastion'
                    assert dialog.query_one('#tunnel-settings').display
                    assert dialog.query_one('#tunnel-key', Select).value == '/keys/other.pem'
                    assert dialog.query_one('#tunnel-address', RadioSet).pressed_button.id == 'tunnel-public'
                    dialog.query_one('#tunnel-user', Input).value = 'jump-user'
                    dialog.query_one('#tunnel-key', Select).value = '/keys/detected.pem'
                await pilot.click('#custom-connect')
                await pilot.pause()
                assert not isinstance(app.screen, CustomConnection)
                open_shell.assert_called_once()
                title, resolve = open_shell.call_args.args
                assert title == 'admin@i-test' + (' (tunnel)' if tunnel else '')
                assert resolve() == Target(
                    instance_id='i-test',
                    ip='1.2.3.4' if public else '10.0.0.1',
                    user='admin',
                    key_file='/keys/other.pem',
                    ssh_only=True,
                    tunnel=Target(
                        'i-bastion',
                        '5.6.7.8',
                        'jump-user',
                        aliases=('bastion',),
                        key_file='/keys/detected.pem',
                        ssh_only=True,
                    )
                    if tunnel
                    else None,
                )

    asyncio.run(run())


@pytest.mark.parametrize('cancel', ['escape', 'button'])
def test_custom_validation_missing_keys_and_cancel(cancel):
    app = SSHApp(mock.Mock(), mock.Mock(), Environment(False, False), 100)

    async def run():
        with (
            mock.patch.object(app, 'load_ec2'),
            mock.patch.object(app, 'load_emr'),
            mock.patch('aws_ssh_utils.commands.custom_connection.list_ssh_key_files', return_value=[]),
            mock.patch(
                'aws_ssh_utils.commands.custom_connection.guess_ec2_user',
                side_effect=ClientError(
                    {'Error': {'Code': 'AccessDenied', 'Message': 'denied'}},
                    'DescribeImages',
                ),
            ),
        ):
            async with app.run_test(size=(100, 35)) as pilot:
                callback = mock.Mock()
                dialog = CustomConnection(app.ec2, {'InstanceId': 'i-test', 'PrivateIpAddress': '10.0.0.1'})
                app.push_screen(dialog, callback)
                await pilot.pause()
                await app.workers.wait_for_complete()
                assert dialog.query_one('#public', RadioButton).disabled
                assert dialog.query_one('#custom-key', Select).value == ''
                assert 'Could not detect' in str(dialog.query_one('#custom-error', Static).content)
                await pilot.click('#custom-connect')
                callback.assert_not_called()
                assert 'username' in str(dialog.query_one('#custom-error', Static).content)
                if cancel == 'escape':
                    await pilot.press('escape')
                else:
                    await pilot.click('#custom-cancel')
                await pilot.pause()
                callback.assert_called_once_with(None)

    asyncio.run(run())


def test_key_discovery_includes_only_private_keys(tmp_path):
    (tmp_path / 'nested').mkdir()
    # Build dummy headers at runtime so secret scanners don't flag this fixture.
    key_template = '-----BEGIN {} PRIVATE KEY-----\nexample\n'
    private = tmp_path / 'nested' / 'ec2.pem'
    private.write_text(key_template.format('RSA'))
    default = tmp_path / 'id_ed25519'
    default.write_text(key_template.format('OPENSSH'))
    (tmp_path / 'id_ed25519.pub').write_text('ssh-ed25519 example')
    (tmp_path / 'known_hosts').write_text('example.com ssh-ed25519 example')
    (tmp_path / 'config').write_text('Host example\n  User ubuntu\n')
    with mock.patch.object(connection, 'SSH_DIR', tmp_path):
        assert connection.list_ssh_key_files() == sorted([str(private), str(default)], key=str.casefold)
    with mock.patch.object(connection, 'SSH_DIR', tmp_path / 'missing'):
        assert connection.list_ssh_key_files() == []


@pytest.mark.parametrize('key', [None, '/keys/custom.pem'])
@pytest.mark.parametrize('failed', [False, True])
def test_custom_ssh_honors_settings_without_automatic_fallbacks(key, failed):
    target = Target('i-test', '1.2.3.4', 'admin', key_file=key, ssh_only=True)
    progress = []
    with (
        mock.patch.object(connection, 'find_ssh_config') as config,
        mock.patch.object(connection.SSMSession, 'open') as ssm,
        mock.patch.object(connection, 'find_ssh_key_file') as find_key,
        mock.patch.object(connection, 'open_ssh', side_effect=OSError('failed') if failed else None) as ssh,
    ):
        result = connection.connect(
            target,
            Environment(True, True),
            on_output=mock.Mock(),
            on_waiting=mock.Mock(),
            on_progress=progress.append,
        )
    ssh.assert_called_once_with('1.2.3.4', 'admin', [key] if key else [], use_defaults=key is None, confirm_host_key=None)
    config.assert_not_called()
    ssm.assert_not_called()
    find_key.assert_not_called()
    assert progress[-1][0].state == ('failed' if failed else 'connected')
    assert (result is None) == failed


def test_tunnel_selection_validation_and_stale_username_results():
    app = SSHApp(mock.Mock(), mock.Mock(), Environment(False, False), 100)
    instance = {'InstanceId': 'i-target', 'PrivateIpAddress': '10.0.0.1'}
    bastions = [
        {'InstanceId': 'i-public', 'PublicIpAddress': '1.2.3.4'},
        {'InstanceId': 'i-private', 'PrivateIpAddress': '10.0.0.2'},
        {'InstanceId': 'i-no-ip'},
    ]

    async def run():
        with (
            mock.patch.object(app, 'load_ec2'),
            mock.patch.object(app, 'load_emr'),
            mock.patch.object(CustomConnection, 'load_defaults'),
            mock.patch.object(CustomConnection, 'load_tunnel_user'),
        ):
            async with app.run_test(size=(140, 60)) as pilot:
                callback = mock.Mock()
                dialog = CustomConnection(app.ec2, instance, [instance, *bastions])
                app.push_screen(dialog, callback)
                await pilot.pause()
                dialog.set_defaults([], 'ubuntu', '')
                assert instance['InstanceId'] not in dialog.tunnel_instances
                select = dialog.query_one('#tunnel-instance', Select)
                select.value = 'i-public'
                await pilot.pause()
                old_generation = dialog.tunnel_generation
                assert dialog.query_one('#custom-connect', Button).disabled
                select.value = 'i-private'
                await pilot.pause()
                dialog.set_tunnel_user(old_generation, 'stale', '')
                assert dialog.query_one('#tunnel-user', Input).value == ''
                assert dialog.query_one('#custom-connect', Button).disabled
                dialog.set_tunnel_user(dialog.tunnel_generation, '', 'Could not detect the username.')
                assert dialog.query_one('#tunnel-address', RadioSet).pressed_button.id == 'tunnel-private'
                assert dialog.query_one('#tunnel-public', RadioButton).disabled
                await pilot.click('#custom-connect')
                callback.assert_not_called()
                assert 'tunnel SSH username' in str(dialog.query_one('#custom-error', Static).content)
                select.value = 'i-no-ip'
                await pilot.pause()
                dialog.set_tunnel_user(dialog.tunnel_generation, 'admin', '')
                await pilot.click('#custom-connect')
                callback.assert_not_called()
                assert 'no available IP' in str(dialog.query_one('#custom-error', Static).content)
                select.value = ''
                await pilot.pause()
                dialog.set_tunnel_user(old_generation, 'stale', '')
                assert not dialog.query_one('#tunnel-settings').display
                await pilot.click('#custom-connect')
                await pilot.pause()
                callback.assert_called_once_with(Target('i-target', '10.0.0.1', 'ubuntu', ssh_only=True))

    asyncio.run(run())


@pytest.mark.parametrize('target_key', [None, '/keys/target key.pem'])
@pytest.mark.parametrize('bastion_key', [None, '/keys/bastion key.pem'])
@pytest.mark.parametrize('failure', [None, 'bastion', 'channel', 'target'])
def test_tunnel_authentication_and_cleanup(tmp_path, target_key, bastion_key, failure):
    bastion = Target('i-jump', '1.2.3.4', 'jump', aliases=('bastion',), key_file=bastion_key, ssh_only=True)
    target = Target('i-target', '10.0.0.1', 'admin', key_file=target_key, ssh_only=True, tunnel=bastion)
    transports = [mock.Mock(), mock.Mock()]
    clients = []
    confirmation = mock.Mock()
    progress = []
    channel = transports[0].open_channel.return_value
    if failure == 'channel':
        transports[0].open_channel.side_effect = OSError('forwarding denied')

    def authenticate(client, hostname, **kwargs):
        index = len(clients)
        clients.append(client)
        client._transport = transports[index]
        assert client._policy.confirm is confirmation
        assert hostname == ('1.2.3.4' if index == 0 else '10.0.0.1')
        key = bastion_key if index == 0 else target_key
        assert kwargs['key_filename'] == ([key] if key else None)
        assert kwargs['username'] == ('jump' if index == 0 else 'admin')
        assert kwargs['allow_agent'] == (key is None)
        assert kwargs['look_for_keys'] == (key is None)
        assert kwargs['sock'] is (None if index == 0 else channel)
        if failure == ('bastion' if index == 0 else 'target'):
            raise OSError('authentication failed')

    with (
        mock.patch.object(connection, 'SSH_DIR', tmp_path),
        mock.patch.object(connection.paramiko.SSHClient, 'connect', autospec=True, side_effect=authenticate),
        mock.patch.object(connection, 'find_ssh_config') as config,
        mock.patch.object(connection.SSMSession, 'open') as ssm,
    ):
        result = connection.connect(
            target,
            Environment(True, True),
            mock.Mock(),
            mock.Mock(),
            progress.append,
            confirmation,
        )
    config.assert_not_called()
    ssm.assert_not_called()
    assert len(progress[-1]) == 1
    assert progress[-1][0].state == ('failed' if failure else 'connected')
    if failure != 'bastion':
        transports[0].open_channel.assert_called_once_with(
            'direct-tcpip',
            ('10.0.0.1', 22),
            ('127.0.0.1', 0),
            timeout=connection.CONNECT_TIMEOUT,
        )
    if failure:
        assert result is None
        if failure == 'target':
            channel.close.assert_called()
    else:
        assert result.via == 'tunnel through bastion'
        for transport in transports:
            transport.close.assert_not_called()
        command = shlex.split(progress[-1][0].command)
        proxy = shlex.split(command[2].removeprefix('ProxyCommand='))
        assert proxy[-3:] == ['-W', '%h:%p', 'jump@1.2.3.4']
        if bastion_key:
            assert proxy[proxy.index('-i') + 1] == bastion_key
        assert command[-1] == 'admin@10.0.0.1'
        result.client.close()
    for transport in transports[: len(clients)]:
        transport.close.assert_called_once()
