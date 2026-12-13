import asyncio
import shlex
import threading
from unittest import mock

import pytest
from botocore.exceptions import ClientError
from rich.spinner import Spinner
from textual.widgets import Button, Input, OptionList, RadioButton, RadioSet, Select, Static

from aws_ssh_utils import connection
from aws_ssh_utils.commands.app import ContextMenu, SSHApp
from aws_ssh_utils.commands.custom_connection import CustomConnection, SaveConnectionAs
from aws_ssh_utils.config import ConnectionSettings, ConnectionStore
from aws_ssh_utils.connection import Environment, Target


@pytest.mark.parametrize('connect_early', [False, True])
def test_saved_settings_are_usable_before_key_discovery_finishes(tmp_path, connect_early):
    store = ConnectionStore(tmp_path / 'config.yaml')
    store.save(
        ConnectionSettings(
            'i-target',
            'admin',
            key_file='/keys/saved.pem',
            tunnel=ConnectionSettings('i-jump', 'jump', 'public', '/keys/jump.pem'),
        ),
    )
    app = SSHApp(mock.Mock(), mock.Mock(), Environment(False, False), 100, config=store)
    instance = {'InstanceId': 'i-target', 'PrivateIpAddress': '10.0.0.1'}
    bastion = {'InstanceId': 'i-jump', 'PublicIpAddress': '1.2.3.4'}
    started = threading.Event()
    release = threading.Event()

    def discover_keys():
        started.set()
        release.wait(timeout=10)
        return ['/keys/discovered.pem']

    async def run():
        with (
            mock.patch.object(app, 'load_ec2'),
            mock.patch.object(app, 'load_emr'),
            mock.patch('aws_ssh_utils.commands.custom_connection.list_ssh_key_files', side_effect=discover_keys),
            mock.patch('aws_ssh_utils.commands.custom_connection.guess_ec2_user') as guess_user,
        ):
            async with app.run_test(size=(140, 60)) as pilot:
                callback = mock.Mock()
                dialog = CustomConnection(app.ec2, instance, [instance, bastion], config=store)
                app.push_screen(dialog, callback)
                try:
                    assert await asyncio.to_thread(started.wait, 5)
                    await pilot.pause(0.2)
                    assert not release.is_set()
                    assert dialog.query_one('#custom-user', Input).value == 'admin'
                    assert dialog.query_one('#custom-key', Select).value == '/keys/saved.pem'
                    assert dialog.query_one('#tunnel-user', Input).value == 'jump'
                    assert dialog.query_one('#tunnel-key', Select).value == '/keys/jump.pem'
                    assert not dialog.query_one('#custom-connect', Button).disabled
                    assert not dialog.query_one('#custom-save', Button).disabled
                    status = dialog.query_one('#custom-loading', Static)
                    assert status.display
                    assert isinstance(status.content, Spinner)
                    assert str(status.content.text) == 'Loading config'
                    assert status.auto_refresh is not None
                    guess_user.assert_not_called()
                    dialog.query_one('#custom-user', Input).value = 'edited'
                    dialog.query_one('#custom-key', Select).value = ''
                    dialog.query_one('#tunnel-user', Input).value = 'edited-jump'
                    dialog.query_one('#tunnel-key', Select).value = ''
                    if connect_early:
                        await pilot.click('#custom-connect')
                        await pilot.pause()
                        callback.assert_called_once()
                        assert callback.call_args.args[0].user == 'edited'
                        assert app.screen is not dialog
                finally:
                    release.set()
                    await app.workers.wait_for_complete()
                    await pilot.pause()
                if not connect_early:
                    assert dialog.query_one('#custom-user', Input).value == 'edited'
                    assert dialog.query_one('#custom-key', Select).value == ''
                    assert dialog.query_one('#tunnel-user', Input).value == 'edited-jump'
                    assert dialog.query_one('#tunnel-key', Select).value == ''
                    assert not status.display
                    assert status.auto_refresh is None
                    dialog.query_one('#custom-key', Select).value = '/keys/discovered.pem'
                    await pilot.click('#custom-connect')
                    await pilot.pause()
                    callback.assert_called_once()
                    assert callback.call_args.args[0].key_file == '/keys/discovered.pem'
                    assert callback.call_args.args[0].tunnel.user == 'edited-jump'

    asyncio.run(run())


@pytest.mark.parametrize('first', ['keys', 'user'])
def test_default_detection_runs_in_parallel_and_footer_waits_for_both(first):
    app = SSHApp(mock.Mock(), mock.Mock(), Environment(False, False), 100)
    started = {task: threading.Event() for task in ('keys', 'user')}
    release = {task: threading.Event() for task in ('keys', 'user')}

    def detect(task, result):
        started[task].set()
        release[task].wait(timeout=10)
        return result

    async def run():
        with (
            mock.patch.object(app, 'load_ec2'),
            mock.patch.object(app, 'load_emr'),
            mock.patch(
                'aws_ssh_utils.commands.custom_connection.list_ssh_key_files',
                side_effect=lambda: detect('keys', ['/keys/detected.pem']),
            ),
            mock.patch(
                'aws_ssh_utils.commands.custom_connection.guess_ec2_user',
                side_effect=lambda *_: detect('user', 'ubuntu'),
            ),
        ):
            async with app.run_test(size=(100, 35)) as pilot:
                dialog = CustomConnection(
                    app.ec2,
                    {'InstanceId': 'i-target', 'KeyName': 'detected', 'PrivateIpAddress': '10.0.0.1'},
                )
                app.push_screen(dialog)
                try:
                    for task in ('keys', 'user'):
                        assert await asyncio.to_thread(started[task].wait, 5)
                    await pilot.pause(0.2)
                    status = dialog.query_one('#custom-loading', Static)
                    assert status.display
                    assert dialog.query_one('#custom-connect', Button).disabled
                    release[first].set()
                    await pilot.pause()
                    assert status.display
                    assert dialog.query_one('#custom-connect', Button).disabled
                finally:
                    for event in release.values():
                        event.set()
                    await app.workers.wait_for_complete()
                    await pilot.pause()
                assert dialog.query_one('#custom-user', Input).value == 'ubuntu'
                assert dialog.query_one('#custom-key', Select).value == '/keys/detected.pem'
                assert not dialog.query_one('#custom-connect', Button).disabled
                assert not status.display
                assert not dialog.loading_tasks

    asyncio.run(run())


def test_key_discovery_failure_clears_loading_and_allows_manual_connection():
    app = SSHApp(mock.Mock(), mock.Mock(), Environment(False, False), 100)

    async def run():
        with (
            mock.patch.object(app, 'load_ec2'),
            mock.patch.object(app, 'load_emr'),
            mock.patch('aws_ssh_utils.commands.custom_connection.list_ssh_key_files', side_effect=OSError('denied')),
            mock.patch('aws_ssh_utils.commands.custom_connection.guess_ec2_user', return_value='ubuntu'),
        ):
            async with app.run_test(size=(100, 35)) as pilot:
                dialog = CustomConnection(app.ec2, {'InstanceId': 'i-target', 'PrivateIpAddress': '10.0.0.1'})
                app.push_screen(dialog)
                await pilot.pause()
                await app.workers.wait_for_complete()
                await pilot.pause()
                assert not dialog.query_one('#custom-loading').display
                assert 'Could not discover' in str(dialog.query_one('#custom-error', Static).content)
                assert not dialog.query_one('#custom-connect', Button).disabled
                assert dialog.query_one('#custom-user', Input).value == 'ubuntu'

    asyncio.run(run())


@pytest.mark.parametrize('height', [24, 35])
def test_slow_config_read_shows_footer_and_can_be_cancelled(height):
    app = SSHApp(mock.Mock(), mock.Mock(), Environment(False, False), 100)
    started = threading.Event()
    release = threading.Event()

    def read_config(*args):
        started.set()
        release.wait(timeout=10)
        return ConnectionSettings('i-target', 'admin')

    async def run():
        with (
            mock.patch.object(app, 'load_ec2'),
            mock.patch.object(app, 'load_emr'),
            mock.patch.object(app.config, 'get', side_effect=read_config),
            mock.patch('aws_ssh_utils.commands.custom_connection.list_ssh_key_files') as discover_keys,
        ):
            async with app.run_test(size=(100, height)) as pilot:
                callback = mock.Mock()
                dialog = CustomConnection(app.ec2, {'InstanceId': 'i-target'}, config=app.config)
                app.push_screen(dialog, callback)
                try:
                    assert await asyncio.to_thread(started.wait, 5)
                    await pilot.pause(0.2)
                    status = dialog.query_one('#custom-loading')
                    assert status.display
                    assert status.region.bottom <= height
                    assert dialog.query_one('#custom-connect', Button).disabled
                    await pilot.press('escape')
                    await pilot.pause()
                    callback.assert_called_once_with(None)
                    assert app.screen is not dialog
                finally:
                    release.set()
                    await app.workers.wait_for_complete()
                    await pilot.pause()
                discover_keys.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize('public', [False, True])
@pytest.mark.parametrize('tunnel', [False, True])
@pytest.mark.parametrize('save', [None, 'instance_id', 'name'])
def test_custom_context_menu_connects_with_selected_settings(public, tunnel, save):
    app = SSHApp(mock.Mock(), mock.Mock(), Environment(True, True), 100)
    instance = {
        'InstanceId': 'i-test',
        'KeyName': 'detected',
        'PrivateIpAddress': '10.0.0.1',
        'PublicIpAddress': '1.2.3.4',
    }
    if save == 'name':
        instance['Tags'] = [{'Key': 'Name', 'Value': 'web'}]
    bastion = {
        'InstanceId': 'i-bastion',
        'Tags': [{'Key': 'Name', 'Value': 'bastion'}],
        'KeyName': 'other',
        'PrivateIpAddress': '10.0.0.2',
        'PublicIpAddress': '5.6.7.8',
    }

    async def run():
        def check_saved_before_connect(*args):
            assert (app.config.get('i-test', 'web') is not None) == bool(save)

        with (
            mock.patch.object(app, 'load_ec2'),
            mock.patch.object(app, 'load_emr'),
            mock.patch.object(app, 'open_shell', side_effect=check_saved_before_connect) as open_shell,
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
                await pilot.click(app.screen.query_one(OptionList), offset=(2, 4))
                await pilot.pause()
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
                await pilot.click('#custom-save' if save else '#custom-connect')
                await pilot.pause()
                if save:
                    assert isinstance(app.screen, SaveConnectionAs)
                    assert app.screen.query_one('#save-name', Button).disabled == (save != 'name')
                    assert app.config.get('i-test') is None
                    open_shell.assert_not_called()
                    await pilot.click('#save-name' if save == 'name' else '#save-instance-id')
                    await pilot.pause()
                    assert app.screen is dialog
                    open_shell.assert_not_called()
                    assert not dialog.query_one('#custom-delete', Button).disabled
                    await pilot.click('#custom-connect')
                    await pilot.pause()
                assert not isinstance(app.screen, CustomConnection)
                open_shell.assert_called_once()
                if save:
                    stored = app.config.get('i-test', 'web')
                    assert stored.instance_id == (None if save == 'name' else 'i-test')
                    assert stored.name == ('web' if save == 'name' else None)
                title, resolve = open_shell.call_args.args
                assert title == ('admin@web' if save == 'name' else 'admin@i-test') + (' (tunnel)' if tunnel else '')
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


def test_cancel_save_choice_returns_to_edited_form_without_saving_or_connecting(tmp_path):
    store = ConnectionStore(tmp_path / 'config.yaml')
    original = ConnectionSettings('i-target', 'original')
    store.save(original)
    app = SSHApp(mock.Mock(), mock.Mock(), Environment(False, False), 100, config=store)
    instance = {'InstanceId': 'i-target', 'PrivateIpAddress': '10.0.0.1', 'Tags': [{'Key': 'Name', 'Value': 'web'}]}

    async def run():
        with (
            mock.patch.object(app, 'load_ec2'),
            mock.patch.object(app, 'load_emr'),
            mock.patch('aws_ssh_utils.commands.custom_connection.list_ssh_key_files', return_value=[]),
        ):
            async with app.run_test(size=(100, 35)) as pilot:
                callback = mock.Mock()
                dialog = CustomConnection(app.ec2, instance, config=store)
                app.push_screen(dialog, callback)
                await pilot.pause()
                await app.workers.wait_for_complete()
                dialog.query_one('#custom-user', Input).value = 'edited'
                await pilot.click('#custom-save')
                await pilot.pause()
                assert isinstance(app.screen, SaveConnectionAs)
                assert not app.screen.query_one('#save-name', Button).disabled
                await pilot.press('escape')
                await pilot.pause()
                assert app.screen is dialog
                assert dialog.query_one('#custom-user', Input).value == 'edited'
                assert store.get('i-target') == original
                callback.assert_not_called()
                # Choosing by name replaces the previous ID preference without connecting.
                await pilot.click('#custom-save')
                await pilot.click('#save-name')
                await pilot.pause()
                callback.assert_not_called()
                assert app.screen is dialog
                assert dialog.query_one('#custom-user', Input).value == 'edited'
                assert store.get('i-target') is None
                assert store.get('i-replacement', 'web') == ConnectionSettings(None, 'edited', name='web')
                await pilot.click('#custom-cancel')
                await pilot.pause()
                callback.assert_called_once_with(None)
                assert store.get('i-replacement', 'web').user == 'edited'

    asyncio.run(run())


@pytest.mark.parametrize('tunnel', [False, True])
@pytest.mark.parametrize('by_name', [False, True])
def test_saved_connections_preload_and_sidebar_uses_saved_settings_after_restart(tmp_path, tunnel, by_name):
    path = tmp_path / 'config.yaml'
    saved = ConnectionSettings(
        None if by_name else 'i-target',
        'admin',
        'public',
        '/keys/not-discovered.pem',
        ConnectionSettings('i-jump', 'jump-user', 'private', '/keys/jump.pem') if tunnel else None,
        name='web' if by_name else None,
    )
    ConnectionStore(path).save(saved)
    app = SSHApp(mock.Mock(), mock.Mock(), Environment(True, True), 100, config=ConnectionStore(path))
    instance = {'InstanceId': 'i-target', 'PrivateIpAddress': '10.0.0.1', 'PublicIpAddress': '1.2.3.4'}
    if by_name:
        instance['Tags'] = [{'Key': 'Name', 'Value': 'web'}]
    bastion = {'InstanceId': 'i-jump', 'PrivateIpAddress': '10.0.0.2', 'PublicIpAddress': '5.6.7.8'}

    async def run():
        with (
            mock.patch.object(app, 'load_ec2'),
            mock.patch.object(app, 'load_emr'),
            mock.patch.object(app, 'open_shell') as open_shell,
            mock.patch(
                'aws_ssh_utils.commands.app.ec2_target',
                return_value=Target('i-target', '10.0.0.1', 'ec2-user'),
            ) as automatic_target,
            mock.patch('aws_ssh_utils.commands.custom_connection.list_ssh_key_files', return_value=[]),
            mock.patch('aws_ssh_utils.commands.custom_connection.guess_ec2_user') as guess_user,
        ):
            async with app.run_test(size=(140, 60)) as pilot:
                app.set_ec2_instances([instance, bastion])
                await pilot.pause()
                await pilot.click('#ec2-list', offset=(2, 1), button=3)
                await pilot.pause()
                await pilot.click(app.screen.query_one(OptionList), offset=(2, 4))
                await pilot.pause()
                await app.workers.wait_for_complete()
                await pilot.pause()
                dialog = app.screen
                assert isinstance(dialog, CustomConnection)
                assert dialog.query_one('#custom-user', Input).value == saved.user
                assert dialog.query_one('#custom-key', Select).value == saved.key_file
                assert dialog.query_one('#custom-address', RadioSet).pressed_button.id == 'public'
                assert not dialog.query_one('#custom-save', Button).disabled
                if tunnel:
                    assert dialog.query_one('#tunnel-instance', Select).value == 'i-jump'
                    assert dialog.query_one('#tunnel-user', Input).value == 'jump-user'
                    assert dialog.query_one('#tunnel-key', Select).value == '/keys/jump.pem'
                    assert dialog.query_one('#tunnel-address', RadioSet).pressed_button.id == 'tunnel-private'
                guess_user.assert_not_called()
                # Connect alone uses this edit once, without replacing the saved preferences.
                dialog.query_one('#custom-user', Input).value = 'temporary'
                await pilot.click('#custom-connect')
                await pilot.pause()
                assert open_shell.call_args.args[1]().user == 'temporary'
                assert ConnectionStore(path).get('i-target', 'web') == saved
                open_shell.reset_mock()
                instance['PublicIpAddress'] = '9.8.7.6'
                await pilot.click('#ec2-list', offset=(2, 1))
                await pilot.pause()
                target = open_shell.call_args.args[1]()
                assert target == saved.resolve([instance, bastion])
                assert target.ip == '9.8.7.6'
                automatic_target.assert_not_called()
                # Explicit context-menu address choices still override automatic saved selection.
                app.open_ec2_shell(instance, public=False)
                assert open_shell.call_args.args[1]() == Target('i-target', '10.0.0.1', 'ec2-user', allow_ssm=False)
                automatic_target.assert_called_once()

    asyncio.run(run())


@pytest.mark.parametrize('failure', [False, True])
def test_delete_saved_settings_keeps_edits_and_handles_name_fallback(failure):
    app = SSHApp(mock.Mock(), mock.Mock(), Environment(False, False), 100)
    shared = ConnectionSettings(None, 'shared', name='web')
    original = ConnectionSettings('i-target', 'admin')
    app.config.save(shared)
    app.config.save(original)
    instance = {'InstanceId': 'i-target', 'Tags': [{'Key': 'Name', 'Value': 'web'}]}

    async def run():
        with (
            mock.patch.object(app, 'load_ec2'),
            mock.patch.object(app, 'load_emr'),
            mock.patch('aws_ssh_utils.commands.custom_connection.list_ssh_key_files', return_value=[]),
        ):
            async with app.run_test(size=(100, 40)) as pilot:
                callback = mock.Mock()
                dialog = CustomConnection(app.ec2, instance, config=app.config)
                app.push_screen(dialog, callback)
                await pilot.pause()
                await app.workers.wait_for_complete()
                await pilot.pause()
                delete = dialog.query_one('#custom-delete', Button)
                save = dialog.query_one('#custom-save', Button)
                cancel = dialog.query_one('#custom-cancel', Button)
                connect = dialog.query_one('#custom-connect', Button)
                assert delete.region.y == save.region.y < cancel.region.y == connect.region.y
                assert delete.region.height == save.region.height == cancel.region.height == connect.region.height == 3
                # Deletion works even with an invalid username and no available IP.
                dialog.query_one('#custom-user', Input).value = 'invalid user'
                if failure:
                    with mock.patch.object(app.config, 'delete', side_effect=PermissionError('read only')):
                        await pilot.click('#custom-delete')
                        await pilot.pause()
                    assert 'read only' in str(dialog.query_one('#custom-error', Static).content)
                    assert app.config.get('i-target', 'web') == original
                    assert not delete.disabled
                else:
                    await pilot.click('#custom-delete')
                    await pilot.pause()
                    assert app.config.get('i-target', 'web') == shared
                    assert dialog.saved == shared
                    assert not delete.disabled
                    assert 'all instances named web' in str(delete.tooltip)
                    await pilot.click('#custom-delete')
                    await pilot.pause()
                    assert app.config.get('i-target', 'web') is None
                    assert app.config.get('i-other', 'web') is None
                    assert dialog.saved is None
                    assert delete.disabled
                assert app.screen is dialog
                callback.assert_not_called()
                assert dialog.query_one('#custom-user', Input).value == 'invalid user'

    asyncio.run(run())


@pytest.mark.parametrize('failure', ['write', 'invalid-file'])
def test_save_failure_keeps_dialog_open_and_does_not_connect(tmp_path, failure):
    store = ConnectionStore(tmp_path / 'config.yaml')
    if failure == 'invalid-file':
        store.path.write_text('[invalid', encoding='utf-8')
    app = SSHApp(mock.Mock(), mock.Mock(), Environment(False, False), 100, config=store)

    async def run():
        with (
            mock.patch.object(app, 'load_ec2'),
            mock.patch.object(app, 'load_emr'),
            mock.patch('aws_ssh_utils.commands.custom_connection.list_ssh_key_files', return_value=[]),
            mock.patch('aws_ssh_utils.commands.custom_connection.guess_ec2_user', return_value='ubuntu'),
            mock.patch('aws_ssh_utils.config.os.replace', side_effect=PermissionError('read only')),
        ):
            async with app.run_test(size=(140, 40)) as pilot:
                callback = mock.Mock()
                dialog = CustomConnection(app.ec2, {'InstanceId': 'i-target', 'PrivateIpAddress': '10.0.0.1'}, config=store)
                app.push_screen(dialog, callback)
                await pilot.pause()
                await app.workers.wait_for_complete()
                await pilot.click('#custom-save')
                await pilot.pause()
                await pilot.click('#save-instance-id')
                await pilot.pause()
                assert app.screen is dialog
                callback.assert_not_called()
                assert 'Could not' in str(dialog.query_one('#custom-error', Static).content)
                assert dialog.query_one('#custom-user', Input).value == 'ubuntu'
                if failure == 'invalid-file':
                    assert store.path.read_text(encoding='utf-8') == '[invalid'
                else:
                    assert not store.path.exists()

    asyncio.run(run())


@pytest.mark.parametrize('missing', ['address', 'tunnel'])
def test_unavailable_saved_settings_do_not_silently_fall_back(tmp_path, missing):
    store = ConnectionStore(tmp_path / 'config.yaml')
    store.save(
        ConnectionSettings(
            'i-target',
            'admin',
            'public' if missing == 'address' else 'private',
            tunnel=ConnectionSettings('i-gone', 'jump') if missing == 'tunnel' else None,
        ),
    )
    app = SSHApp(mock.Mock(), mock.Mock(), Environment(False, False), 100, config=store)

    async def run():
        with (
            mock.patch.object(app, 'load_ec2'),
            mock.patch.object(app, 'load_emr'),
            mock.patch('aws_ssh_utils.commands.custom_connection.list_ssh_key_files', return_value=[]),
        ):
            async with app.run_test(size=(140, 40)) as pilot:
                callback = mock.Mock()
                dialog = CustomConnection(app.ec2, {'InstanceId': 'i-target', 'PrivateIpAddress': '10.0.0.1'}, config=store)
                app.push_screen(dialog, callback)
                await pilot.pause()
                await app.workers.wait_for_complete()
                await pilot.pause()
                await pilot.click('#custom-save')
                await pilot.pause()
                callback.assert_not_called()
                assert 'unavailable' in str(dialog.query_one('#custom-error', Static).content) or missing == 'address'
                if missing == 'address':
                    assert 'no available IP' in str(dialog.query_one('#custom-error', Static).content)
                    await pilot.click('#private')
                else:
                    dialog.query_one('#tunnel-instance', Select).value = ''
                # The second click must wait for the first button press effect to finish.
                await pilot.pause(dialog.query_one('#custom-save', Button).active_effect_duration)
                await pilot.click('#custom-save')
                await pilot.pause()
                await pilot.click('#save-instance-id')
                await pilot.pause()
                callback.assert_not_called()
                assert app.screen is dialog
                assert store.get('i-target') == ConnectionSettings('i-target', 'admin')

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
                await pilot.pause(0.2)
                old_generation = dialog.tunnel_generation
                assert dialog.query_one('#custom-connect', Button).disabled
                assert dialog.query_one('#custom-loading').display
                select.value = 'i-private'
                await pilot.pause()
                dialog.set_tunnel_user(old_generation, 'stale', '')
                assert dialog.query_one('#tunnel-user', Input).value == ''
                assert dialog.query_one('#custom-connect', Button).disabled
                assert 'tunnel' in dialog.loading_tasks
                dialog.set_tunnel_user(dialog.tunnel_generation, '', 'Could not detect the username.')
                assert not dialog.query_one('#custom-loading').display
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
                assert not dialog.query_one('#custom-loading').display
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
