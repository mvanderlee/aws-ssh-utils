import asyncio
from unittest import mock

import pytest
from botocore.exceptions import ClientError
from textual.widgets import Input, OptionList, RadioButton, Select, Static

from aws_ssh_utils import connection
from aws_ssh_utils.commands.app import ContextMenu, SSHApp
from aws_ssh_utils.commands.custom_connection import CustomConnection
from aws_ssh_utils.connection import Environment, Target


@pytest.mark.parametrize('public', [False, True])
def test_custom_context_menu_connects_with_selected_settings(public):
    app = SSHApp(mock.Mock(), mock.Mock(), Environment(True, True), 100)
    instance = {
        'InstanceId': 'i-test',
        'KeyName': 'detected',
        'PrivateIpAddress': '10.0.0.1',
        'PublicIpAddress': '1.2.3.4',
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
            async with app.run_test(size=(140, 40)) as pilot:
                app.set_ec2_instances([instance])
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
                await pilot.click('#custom-connect')
                await pilot.pause()
                assert not isinstance(app.screen, CustomConnection)
                open_shell.assert_called_once()
                title, resolve = open_shell.call_args.args
                assert title == 'admin@i-test'
                assert resolve() == Target(
                    instance_id='i-test',
                    ip='1.2.3.4' if public else '10.0.0.1',
                    user='admin',
                    key_file='/keys/other.pem',
                    ssh_only=True,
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
