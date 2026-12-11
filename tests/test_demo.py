import asyncio
import json
from unittest import mock
from xml.etree import ElementTree

import boto3
import pytest

from aws_ssh_utils.connection import Environment, Target
from tools.demo import INSTANCES, SIZE, DemoSession, demo_app, demo_connect, tour
from tools.prepare_demo_cast import trim_start


def test_demo_shell_never_executes_unknown_commands():
    session = DemoSession(Target('i-demo', '', 'ubuntu'), 'AWS SSM')
    session.recv(65536)
    with mock.patch('subprocess.Popen', side_effect=AssertionError('Must not execute commands')):
        session.send(b'cat ~/.aws/credentials; curl https://example.com\r')
        session.close()
        output = b''.join(iter(lambda: session.recv(65536), b''))
    assert b'Demo only: command not executed.' in output
    assert session.closed


def test_demo_uses_temporary_settings_and_blocks_aws():
    with demo_app() as app:
        path = app.config.path
        assert path.is_file()
        assert app.config.account == '000000000000'
        with pytest.raises(RuntimeError, match='AWS is disabled'):
            boto3.Session()
    assert not path.exists()


@pytest.mark.parametrize(('instance', 'success'), [(INSTANCES[-1], 2), (INSTANCES[0], 1)])
def test_demo_shows_connection_attempts_before_opening_shell(instance, success):
    progress = []
    result = demo_connect(
        Target(instance['InstanceId'], instance['PrivateIpAddress'], 'ubuntu'),
        Environment(True, False),
        on_progress=progress.append,
    )
    try:
        assert [attempt.state for attempt in progress[0]] == ['pending'] * 3
        for index in range(success + 1):
            assert any(attempts[index].state == 'connecting' for attempts in progress)
        assert [attempt.state for attempt in progress[-1]] == ['failed'] * success + ['connected'] + ['pending'] * (2 - success)
        assert result.via == ('AWS SSM' if success == 1 else 'demo-app')
    finally:
        result.client.close()


def test_recording_starts_at_launch_and_preserves_intentional_pauses(tmp_path):
    source, destination = tmp_path / 'raw.cast', tmp_path / 'demo.cast'
    events = [
        {'version': 2, 'width': 132, 'height': 42},
        [0.2, 'o', '\x1b[?25l'],
        [18.0, 'o', 'demo@workstation:~$ '],
        [18.5, 'o', 'u'],
        [21.0, 'o', 'vx aws-ssh-utils'],
        [25.0, 'o', 'Connecting via AWS SSM ...'],
        [28.0, 'o', 'Connected via AWS SSM'],
    ]
    source.write_text('\n'.join(json.dumps(event) for event in events), encoding='utf-8')
    trim_start(source, destination)
    trimmed = [json.loads(line) for line in destination.read_text(encoding='utf-8').splitlines()]
    assert trimmed[0] == events[0]
    assert trimmed[1] == [0.1, 'o', 'demo@workstation:~$ ']
    assert [event[0] for event in trimmed[1:]] == [0.1, 0.6, 3.1, 7.1, 10.1]
    assert [event[2] for event in trimmed[1:]] == [event[2] for event in events[2:]]


def test_documentation_tour_renders_all_screens(tmp_path):
    async def run():
        with demo_app() as app:
            async with app.run_test(size=SIZE) as pilot:
                await tour(pilot, tmp_path)

    asyncio.run(run())
    expected = {'overview', 'context-menu', 'custom-ssh', 'save-options', 'emr'}
    assert {path.stem for path in tmp_path.glob('*.svg')} == expected
    contents = {}
    for path in tmp_path.glob('*.svg'):
        root = ElementTree.fromstring(path.read_text(encoding='utf-8'))  # noqa: S314 - generated locally by our own app
        assert root.tag.endswith('svg')
        contents[path.stem] = ''.join(root.itertext()).replace('\xa0', ' ')
    assert 'api-demo-01' in contents['overview']
    assert 'Custom SSH options' in contents['context-menu']
    assert 'Save by instance ID' in contents['save-options']
    assert 'analytics-demo' in contents['emr']
    assert 'Primary' in contents['emr']
