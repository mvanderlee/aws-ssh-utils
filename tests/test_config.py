from dataclasses import replace
from pathlib import Path
from unittest import mock

import pytest
from platformdirs.macos import MacOS
from platformdirs.unix import Unix
from platformdirs.windows import Windows
from ruamel.yaml import YAML

from aws_ssh_utils.config import ConfigError, ConnectionSettings, ConnectionStore, config_path


@pytest.mark.parametrize(
    ('platform', 'xdg', 'relative'),
    [
        (Unix, False, '.config/aws-ssh/config.yaml'),
        (Unix, True, 'custom-config/aws-ssh/config.yaml'),
        (MacOS, False, 'Library/Application Support/aws-ssh/config.yaml'),
        (Windows, False, 'AppData/Roaming/aws-ssh/config.yaml'),
    ],
)
def test_platform_config_locations(tmp_path, monkeypatch, platform, xdg, relative):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    monkeypatch.delenv('XDG_CONFIG_HOME', raising=False)
    if xdg:
        # XDG requires an absolute POSIX path even when this test runs on Windows.
        monkeypatch.setenv('XDG_CONFIG_HOME', '/custom-config')
    with (
        mock.patch('platformdirs.PlatformDirs', platform),
        mock.patch('platformdirs.windows.get_win_folder', return_value=str(tmp_path / 'AppData' / 'Roaming')) as win_folder,
    ):
        assert config_path() == (Path('/custom-config/aws-ssh/config.yaml') if xdg else tmp_path / relative)
        if platform is Windows:
            win_folder.assert_called_once_with('CSIDL_APPDATA')
    assert not (tmp_path / relative).exists()


def test_connections_round_trip_and_are_scoped_to_account_region_and_instance(tmp_path):
    path = tmp_path / 'nested' / 'config.yaml'
    settings = ConnectionSettings('i-target', 'admin', 'public', 'C:\\Users\\me\\.ssh\\key.pem')
    store = ConnectionStore(path, account='123', region='eu-west-1')
    assert store.get('i-target') is None
    assert not path.exists()
    store.save(settings)
    other_account = ConnectionStore(path, account='456', region='eu-west-1')
    other_region = ConnectionStore(path, account='123', region='eu-west-2')
    assert other_account.get('i-target') is None
    assert other_region.get('i-target') is None
    assert store.get('i-other') is None
    other_account.save(replace(settings, user='other-account'))
    other_region.save(replace(settings, user='other-region'))
    store.save(replace(settings, instance_id='i-other'))
    tunnel = ConnectionSettings('i-jump', 'jump-user', 'private', '/keys/with spaces/é.pem')
    store.save(replace(settings, tunnel=tunnel))
    assert ConnectionStore(path, account='123', region='eu-west-1').get('i-target') == replace(settings, tunnel=tunnel)
    assert other_account.get('i-target').user == 'other-account'
    assert other_region.get('i-target').user == 'other-region'
    store.save(replace(settings, key_file=None))
    assert store.get('i-target') == replace(settings, key_file=None)
    document = YAML(typ='safe').load(path)
    assert document['version'] == 1
    assert 'connections' not in document
    accounts = document['accounts']
    assert set(accounts) == {'123', '456'}
    assert set(accounts['123']) == {'eu-west-1', 'eu-west-2'}
    entries = accounts['123']['eu-west-1']
    assert len(entries) == 2
    assert all('account' not in entry and 'region' not in entry for entry in entries)
    assert len(accounts['123']['eu-west-2']) == 1
    assert len(accounts['456']['eu-west-1']) == 1


def test_save_preserves_unrelated_settings_comments_and_previous_file_on_failure(tmp_path):
    path = tmp_path / 'config.yaml'
    path.write_text('# User preferences\ndefaults:\n  user: ubuntu\n', encoding='utf-8')
    store = ConnectionStore(path)
    store.save(ConnectionSettings('i-target', 'admin'))
    original = path.read_bytes()
    assert b'# User preferences' in original
    assert YAML(typ='safe').load(original.decode())['defaults']['user'] == 'ubuntu'
    with mock.patch('aws_ssh_utils.config.os.replace', side_effect=PermissionError('read only')):
        with pytest.raises(ConfigError, match='Could not save'):
            store.save(ConnectionSettings('i-target', 'changed'))
    assert path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize(
    'content',
    [
        '[broken',
        'version: 2',
        'accounts: invalid',
        'accounts: [1]',
        'version: 1\nversion: 1',
        '!!python/object:builtins.object {}',
    ],
)
def test_invalid_config_is_reported_and_never_overwritten(tmp_path, content):
    path = tmp_path / 'config.yaml'
    path.write_text(content, encoding='utf-8')
    store = ConnectionStore(path)
    with pytest.raises(ConfigError):
        store.get('i-test')
    with pytest.raises(ConfigError):
        store.save(ConnectionSettings('i-test', 'admin'))
    with pytest.raises(ConfigError):
        store.delete(ConnectionSettings('i-test', 'admin'))
    assert path.read_text(encoding='utf-8') == content


@pytest.mark.parametrize('by_name', [False, True])
def test_delete_preserves_other_entries_scopes_comments_and_file_on_failure(tmp_path, by_name):
    path = tmp_path / 'config.yaml'
    path.write_text('# Keep this comment\ndefaults: {user: ubuntu}\n', encoding='utf-8')
    store = ConnectionStore(path, account='123', region='eu-west-1')
    shared = ConnectionSettings(None, 'shared', name='web')
    override = ConnectionSettings('i-target', 'admin')
    for settings in (shared, override, ConnectionSettings('i-other', 'other')):
        store.save(settings)
    others = [
        ConnectionStore(path, account='456', region='eu-west-1'),
        ConnectionStore(path, account='123', region='eu-west-2'),
    ]
    selected = shared if by_name else override
    for other in others:
        other.save(selected)
    original = path.read_bytes()
    with mock.patch('aws_ssh_utils.config.os.replace', side_effect=PermissionError('read only')):
        with pytest.raises(ConfigError, match='Could not save'):
            store.delete(selected)
    assert path.read_bytes() == original
    store.delete(selected)
    assert store.get('i-target', 'web') == (override if by_name else shared)
    assert store.get('i-new', 'web') == (None if by_name else shared)
    assert store.get('i-other').user == 'other'
    for other in others:
        assert other.get('i-target', 'web') == selected
    assert '# Keep this comment' in path.read_text(encoding='utf-8')
    assert YAML(typ='safe').load(path)['defaults'] == {'user': 'ubuntu'}
    after_delete = path.read_bytes()
    store.delete(selected)
    assert path.read_bytes() == after_delete


def test_delete_missing_file_does_not_create_it(tmp_path):
    store = ConnectionStore(tmp_path / 'config.yaml')
    store.delete(ConnectionSettings('i-target', 'admin'))
    assert not store.path.exists()


def test_name_settings_follow_replacements_and_instance_id_overrides_take_precedence(tmp_path):
    path = tmp_path / 'config.yaml'
    store = ConnectionStore(path, account='123', region='eu-west-1')
    shared = ConnectionSettings(None, 'ubuntu', name='web')
    store.save(shared)
    for instance_id in ('i-old', 'i-new'):
        assert store.get(instance_id, 'web') == shared
    assert store.get('i-new', 'Web') is None
    assert store.get('i-new', 'other') is None
    assert store.get('i-new') is None
    assert ConnectionStore(path, account='456', region='eu-west-1').get('i-new', 'web') is None
    assert ConnectionStore(path, account='123', region='eu-west-2').get('i-new', 'web') is None
    override = ConnectionSettings('i-new', 'admin')
    store.save(override)
    assert store.get('i-new', 'web') == override
    store.save(replace(shared, user='updated'))
    assert store.get('i-new', 'web') == override
    assert store.get('i-replacement', 'web').user == 'updated'
    assert len(YAML(typ='safe').load(path)['accounts']['123']['eu-west-1']) == 2


def test_repeated_saves_keep_one_layout_comment(tmp_path):
    path = tmp_path / 'config.yaml'
    store = ConnectionStore(path, account='123', region='eu-west-1')
    for user in ('ubuntu', 'admin', 'ubuntu'):
        store.save(ConnectionSettings(None, user, name='web'))
    text = path.read_text(encoding='utf-8')
    assert text.count('# Account ID -> region -> saved connections.') == 1
    assert '# Account ID -> region -> saved connections.\naccounts:' in text
    assert store.get('i-test', 'web').user == 'ubuntu'


def test_lookup_and_save_only_validate_selected_account_and_region(tmp_path):
    path = tmp_path / 'config.yaml'
    path.write_text(
        '''version: 1
accounts:
  "123":
    # Keep account comment
    eu-west-1:
      - name: web
        user: ubuntu
    eu-west-2: invalid-unselected-region
  "456": invalid-unselected-account
''',
        encoding='utf-8',
    )
    store = ConnectionStore(path, account='123', region='eu-west-1')
    assert store.get('i-test', 'web').user == 'ubuntu'
    store.save(ConnectionSettings(None, 'admin', name='web'))
    assert store.get('i-test', 'web').user == 'admin'
    document = YAML(typ='safe').load(path)
    assert document['accounts']['123']['eu-west-2'] == 'invalid-unselected-region'
    assert document['accounts']['456'] == 'invalid-unselected-account'
    assert '# Keep account comment' in path.read_text(encoding='utf-8')
    for account, region in [('123', 'eu-west-2'), ('456', 'eu-west-1')]:
        other = ConnectionStore(path, account=account, region=region)
        original = path.read_bytes()
        with pytest.raises(ConfigError, match='Expected a'):
            other.get('i-test', 'web')
        with pytest.raises(ConfigError, match='Expected a'):
            other.save(ConnectionSettings(None, 'admin', name='web'))
        assert path.read_bytes() == original


@pytest.mark.parametrize(
    'content',
    [
        'version: 1\naccounts: invalid',
        'version: 1\naccounts: {"123": invalid}',
        'version: 1\naccounts: {"123": {eu-west-1: invalid}}',
        'version: 1\naccounts: {"123": {eu-west-1: [1]}}',
    ],
)
def test_invalid_grouping_is_reported_without_overwriting(tmp_path, content):
    path = tmp_path / 'config.yaml'
    path.write_text(content, encoding='utf-8')
    store = ConnectionStore(path, account='123', region='eu-west-1')
    with pytest.raises(ConfigError):
        store.get('i-test')
    with pytest.raises(ConfigError):
        store.save(ConnectionSettings('i-test', 'admin'))
    assert path.read_text(encoding='utf-8') == content


def test_switching_to_name_replaces_only_current_instance_override(tmp_path):
    store = ConnectionStore(tmp_path / 'config.yaml')
    store.save(ConnectionSettings('i-current', 'old-user'))
    store.save(ConnectionSettings('i-other', 'other-user'))
    shared = ConnectionSettings(None, 'shared-user', name='web')
    store.save(shared, replace_instance_id='i-current')
    assert store.get('i-current', 'web') == shared
    assert store.get('i-current') is None
    assert store.get('i-other', 'web').user == 'other-user'


def test_shared_names_resolve_the_clicked_instance_without_guessing():
    instances = [
        {'InstanceId': 'i-1', 'PrivateIpAddress': '10.0.0.1', 'Tags': [{'Key': 'Name', 'Value': 'web'}]},
        {'InstanceId': 'i-2', 'PrivateIpAddress': '10.0.0.2', 'Tags': [{'Key': 'Name', 'Value': 'web'}]},
        {'InstanceId': 'i-3', 'PrivateIpAddress': '10.0.0.3'},
    ]
    saved = ConnectionSettings(None, 'admin', name='web')
    assert saved.resolve(instances, 'i-2').ip == '10.0.0.2'
    assert saved.resolve(instances, 'i-1').instance_id == 'i-1'
    with pytest.raises(ConfigError, match='Multiple instances'):
        saved.resolve(instances)
    with pytest.raises(ConfigError, match='unavailable'):
        saved.resolve(instances, 'i-3')


@pytest.mark.parametrize('identity', [{}, {'name': ''}, {'name': ' '}, {'name': 123}, {'instance_id': 'i-1', 'name': 'web'}])
def test_connection_requires_exactly_one_valid_id_or_name(identity):
    with pytest.raises(ConfigError):
        ConnectionSettings.from_dict({'user': 'admin', **identity})


@pytest.mark.parametrize('changes', [{'user': ''}, {'user': 'two words'}, {'address': 'auto'}, {'key_file': 123}])
def test_invalid_connection_settings_are_rejected(changes):
    with pytest.raises(ConfigError):
        ConnectionSettings.from_dict({'instance_id': 'i-test', 'user': 'admin', **changes})


def test_saved_settings_resolve_current_addresses_and_reject_unavailable_hosts():
    settings = ConnectionSettings('i-target', 'admin', 'public', tunnel=ConnectionSettings('i-jump', 'jump-user'))
    instances = [
        {'InstanceId': 'i-target', 'PublicIpAddress': '1.2.3.4'},
        {'InstanceId': 'i-jump', 'PrivateIpAddress': '10.0.0.2'},
    ]
    target = settings.resolve(instances)
    assert target.ip == '1.2.3.4'
    assert target.ssh_only
    assert target.tunnel.ip == '10.0.0.2'
    instances[0]['PublicIpAddress'] = '5.6.7.8'
    assert settings.resolve(instances).ip == '5.6.7.8'
    with pytest.raises(ConfigError, match='i-jump is unavailable'):
        settings.resolve(instances[:1])
    del instances[0]['PublicIpAddress']
    with pytest.raises(ConfigError, match='no public IP'):
        settings.resolve(instances)
