"""Run the real UI with fictional data, or capture a scripted documentation tour.

Run from the repository root: python -m tools.demo --help
No AWS session, SSH process, local shell, or real SSH key discovery is used.
"""

import argparse
import asyncio
import queue
import shlex
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

from loguru import logger
from textual.pilot import Pilot
from textual.widgets import Button, OptionList, Static, TabbedContent, TabPane, Tree

from aws_ssh_utils.commands.app import Cluster, SSHApp
from aws_ssh_utils.config import ConnectionSettings, ConnectionStore
from aws_ssh_utils.connection import Attempt, Connection, Environment, Target, ssm_command
from aws_ssh_utils.session import SSMSession
from aws_ssh_utils.terminal import ShellStatus, Terminal

if TYPE_CHECKING:
    from mypy_boto3_ec2 import EC2Client
    from mypy_boto3_ec2.type_defs import InstanceTypeDef as EC2InstanceTypeDef
    from mypy_boto3_emr import EMRClient
    from mypy_boto3_emr.type_defs import InstanceTypeDef as EMRInstanceTypeDef

SIZE = (132, 42)
KEYS = ['~/.ssh/demo-app.pem', '~/.ssh/demo-bastion.pem']
INSTANCES = [
    {
        'InstanceId': f'i-0000000000000000{index}',
        'Tags': [{'Key': 'Name', 'Value': name}],
        'PrivateIpAddress': f'10.42.1.{10 + index}',
        **({'PublicIpAddress': f'192.0.2.{10 + index}'} if public else {}),
        'InstanceType': kind,
        'VpcId': 'vpc-00000000000000001',
        'ImageId': 'ami-00000000000000001',
        'KeyName': 'demo-bastion' if name == 'bastion-demo' else 'demo-app',
    }
    for index, (name, kind, public) in enumerate(
        [
            ('api-demo-01', 't3.medium', True),
            ('api-demo-02', 't3.medium', False),
            ('bastion-demo', 't3.micro', True),
            ('cache-demo', 'r6i.large', False),
            ('web-demo-01', 't3.small', True),
            ('worker-demo-01', 'm6i.large', False),
        ],
        start=1,
    )
]
GROUPS = {
    'Primary': [{'Ec2InstanceId': 'i-00000000000000011', 'PrivateIpAddress': '10.42.2.11'}],
    'Core': [
        {'Ec2InstanceId': 'i-00000000000000012', 'PrivateIpAddress': '10.42.2.12'},
        {'Ec2InstanceId': 'i-00000000000000013', 'PrivateIpAddress': '10.42.2.13'},
    ],
}


class DemoEC2:
    def describe_images(self, **kwargs):
        return {'Images': [{'Name': 'ubuntu-demo'}]}


class DemoEMR:
    def describe_cluster(self, **kwargs):
        return {'Cluster': {'Ec2InstanceAttributes': {'Ec2KeyName': 'demo-app'}, 'Tags': []}}


class DemoSession(SSMSession):
    """An in-memory terminal: commands select canned output, never execute anything."""

    def __init__(self, target: Target, via: str):
        self.closed = False
        self.output: queue.Queue[bytes] = queue.Queue()
        self.pending = b''
        self.line = ''
        self.host = next(
            (i['Tags'][0]['Value'] for i in INSTANCES if i['InstanceId'] == target.instance_id),
            'analytics-demo',
        )
        self.user = 'ssm-user' if via == 'AWS SSM' else target.user
        self.prompt = f'\x1b[32m{self.user}@{self.host}\x1b[0m:~$ '
        self.emit(
            '\x1b[1;36mAWS SSH  /  demo environment\x1b[0m\r\n'
            'All hosts and command output are fictional.\r\n\r\n'
            f'Connected to {self.host} via {via}.\r\n'
            'Type help for the simulated commands.\r\n\r\n' + self.prompt,
        )

    def emit(self, text: str):
        self.output.put(text.encode())

    def recv(self, nbytes: int) -> bytes:
        if not self.pending:
            self.pending = self.output.get()
        result, self.pending = self.pending[:nbytes], self.pending[nbytes:]
        return result

    def send(self, data: bytes) -> int:
        text = data.decode(errors='replace')
        if '\x1b' in text:
            return len(data)
        for char in text.replace('\r\n', '\r').replace('\n', '\r'):
            if char == '\r':
                self.emit('\r\n')
                self.run_command(self.line.strip())
                self.line = ''
                if not self.closed:
                    self.emit(self.prompt)
            elif char in ('\x7f', '\b'):
                if self.line:
                    self.line = self.line[:-1]
                    self.emit('\b \b')
            elif char == '\x03':
                self.line = ''
                self.emit('^C\r\n' + self.prompt)
            elif char.isprintable():
                self.line += char
                self.emit(char)
        return len(data)

    def run_command(self, command: str):
        responses = {
            'help': 'Simulated commands: hostname, whoami, uptime, df -h, systemctl --failed, clear, exit',
            'hostname': self.host,
            'whoami': self.user,
            'uptime': '12:00:00 up 7 days,  3:42,  1 user,  load average: 0.12, 0.08, 0.05',
            'df -h': (
                'Filesystem      Size  Used Avail Use% Mounted on\r\n'
                '/dev/nvme0n1p1   40G  8.2G   32G  21% /\r\n'
                'tmpfs           2.0G     0  2.0G   0% /dev/shm'
            ),
            'systemctl --failed': '  UNIT  LOAD  ACTIVE  SUB  DESCRIPTION\r\n\r\n0 loaded units listed.',
        }
        if command in ('exit', 'logout'):
            self.close()
        elif command == 'clear':
            self.emit('\x1b[2J\x1b[H')
        elif command:
            self.emit(responses.get(command, 'Demo only: command not executed. Type help.') + '\r\n\r\n')

    def resize_pty(self, width: int, height: int):
        pass

    def close(self):
        if not self.closed:
            self.closed = True
            self.output.put(b'')


def demo_connect(target: Target, env: Environment, *, delay: float = 0, **kwargs) -> Connection:
    """Exercise the real connection checklist with paced, entirely simulated outcomes."""
    host = next((i['Tags'][0]['Value'] for i in INSTANCES if i['InstanceId'] == target.instance_id), 'analytics-demo')

    def attempt(via: str, command: str) -> Attempt:
        return Attempt(via, command, lambda: DemoSession(target, via))

    ssm = attempt('AWS SSM', shlex.join(ssm_command(target.instance_id, env)))
    if target.tunnel:
        attempts = [attempt('tunnel through bastion-demo', f'ssh -J ubuntu@bastion-demo {target.user}@{target.ip}')]
        success = 0
    elif target.ssh_only:
        attempts = [attempt('demo-app', f'ssh -i {KEYS[0]} {target.user}@{target.ip}')]
        success = 0
    elif target.ssm_only:
        attempts = [ssm]
        success = 0
    else:
        attempts = [
            attempt(f'ssh config ({host})', f'ssh {host}'),
            ssm,
            attempt('demo-app', f'ssh -i {KEYS[0]} {target.user}@{target.ip}'),
        ]
        success = 2 if host == 'worker-demo-01' else 1

    def publish():
        kwargs['on_progress'](list(attempts))
        if delay:
            time.sleep(delay)

    publish()
    for index in range(success + 1):
        attempts[index] = replace(attempts[index], state='connecting')
        publish()
        if index == success:
            attempts[index] = replace(attempts[index], state='connected')
            publish()
            return Connection(attempts[index].open_client(), attempts[index].via)
        detail = (
            'Instance is not managed by SSM (simulated)'
            if attempts[index].via == 'AWS SSM'
            else 'Connection timed out (simulated)'
        )
        attempts[index] = replace(attempts[index], state='failed', detail=detail)
        publish()
    raise RuntimeError('No simulated connection strategy succeeded')


class DemoStatus(ShellStatus):
    """Use a fixed timestamp and duration so captures are repeatable."""

    def compose(self):
        yield Static(f'Connected via {self.via} | simulated session', classes='via')
        yield Static('00:00:12', classes='duration')

    def on_mount(self):
        pass

    def tick(self):
        pass


class DemoApp(SSHApp):
    TITLE = 'AWS SSH — fictional demo'

    def load_ec2(self):  # pyright: ignore[reportIncompatibleMethodOverride]
        self.set_ec2_instances(cast('list[EC2InstanceTypeDef]', INSTANCES), {'vpc-00000000000000001': 'demo-network'})

    def load_emr(self):  # pyright: ignore[reportIncompatibleMethodOverride]
        self.set_clusters([Cluster('j-DEMOANALYTICS', 'analytics-demo'), Cluster('j-DEMOBATCH', 'batch-demo')])
        self.set_emr_loading(0)

    def load_cluster_instances(self, cluster_id: str):  # pyright: ignore[reportIncompatibleMethodOverride]
        self.set_cluster_instances(cluster_id, cast('dict[str, list[EMRInstanceTypeDef]]', GROUPS))


@contextmanager
def demo_app(*, attempt_delay: float = 0) -> Iterator[DemoApp]:
    with (
        TemporaryDirectory(prefix='aws-ssh-demo-') as directory,
        patch('aws_ssh_utils.commands.app.connect', side_effect=partial(demo_connect, delay=attempt_delay)),
        patch('aws_ssh_utils.commands.app.ShellStatus', DemoStatus),
        patch('aws_ssh_utils.commands.custom_connection.list_ssh_key_files', return_value=KEYS),
        patch('boto3.Session', side_effect=RuntimeError('AWS is disabled in the demo')),
        patch('paramiko.SSHClient.connect', side_effect=RuntimeError('SSH is disabled in the demo')),
        patch.object(SSMSession, 'open', side_effect=RuntimeError('SSM is disabled in the demo')),
    ):
        store = ConnectionStore(Path(directory) / 'config.yaml', account='000000000000', region='eu-west-1')
        store.save(ConnectionSettings(INSTANCES[-2]['InstanceId'], 'ubuntu', key_file=KEYS[0]))
        ec2, emr = cast('EC2Client', DemoEC2()), cast('EMRClient', DemoEMR())
        yield DemoApp(ec2, emr, Environment(True, False, 'demo', 'eu-west-1'), 1000, config=store)


async def tour(pilot: Pilot, output: Path | None, hold: float = 0):
    app = pilot.app

    async def capture(name: str):
        await pilot.pause(hold)
        if output is not None:
            output.mkdir(parents=True, exist_ok=True)
            (output / f'{name}.svg').write_text(app.export_screenshot(), encoding='utf-8')

    await pilot.pause()
    await pilot.pause(hold)
    instances = app.query_one('#ec2-list', OptionList)
    instances.focus()
    instances.highlighted = 0
    await pilot.pause(hold / 2)
    for _ in range(len(INSTANCES) - 1):
        await pilot.press('down')
        await pilot.pause(hold / 2)
    await pilot.press('enter')
    for _ in range(800):
        if app.query(Terminal):
            break
        await pilot.pause(0.05)
    else:
        raise RuntimeError('Demo terminal did not open')
    await pilot.pause()
    await pilot.pause(hold)
    app.query_one('#ec2-list', OptionList).highlighted = 0
    await pilot.pause(hold / 2)
    await pilot.click('#ec2-list', offset=(3, 1))
    for _ in range(800):
        if len(app.query(Terminal)) == 2:
            break
        await pilot.pause(0.05)
    else:
        raise RuntimeError('Second demo terminal did not open')
    await pilot.pause()
    await pilot.pause(hold / 2)
    for command in ('hostname', 'df -h'):
        for character in command:
            await pilot.press(character)
            await pilot.pause(hold / 30)
        await pilot.pause(hold / 2)
        await pilot.press('enter')
        await pilot.pause(hold)
    await capture('overview')

    await pilot.click('#ec2-list', offset=(3, 1), button=3)
    menu = app.screen.query_one(OptionList)
    menu.highlighted = 0
    await pilot.pause(hold)
    for _ in range(menu.get_option_index('custom')):
        await pilot.press('down')
        await pilot.pause(hold / 3)
    await capture('context-menu')
    await pilot.press('enter')
    for _ in range(100):
        if not app.screen.query_one('#custom-connect', Button).disabled:
            break
        await pilot.pause(0.05)
    else:
        raise RuntimeError('Demo SSH options did not finish loading')
    await capture('custom-ssh')
    app.screen.query_one('#custom-save', Button).focus()
    await pilot.pause(hold / 2)
    await pilot.click('#custom-save')
    await capture('save-options')
    await pilot.press('escape')
    await pilot.pause(hold / 2)
    app.screen.query_one('#custom-cancel', Button).focus()
    await pilot.pause(hold / 2)
    await pilot.click('#custom-cancel')
    await pilot.pause()
    await pilot.pause(hold / 2)

    sidebar = app.query_one('#sidebar', TabbedContent)
    await pilot.click(sidebar.get_tab(list(sidebar.query(TabPane))[1]))
    await pilot.pause()
    await pilot.pause(hold / 2)
    tree = app.query_one('#emr-tree', Tree)
    tree.root.children[0].expand()
    await pilot.pause(0.2)
    await capture('emr')


def show_launch():
    """Illustrate the public entry point without executing uvx or accessing AWS."""
    sys.stdout.write(
        '\x1b[2J\x1b[H\x1b[36mAWS SSH Utils - simulated walkthrough\x1b[0m\r\n'
        'Fictional servers and connection outcomes.\r\n\r\n'
        '\x1b[32mdemo@workstation\x1b[0m:~$ ',
    )
    sys.stdout.flush()
    time.sleep(0.5)
    for character in 'uvx aws-ssh-utils':
        sys.stdout.write(character)
        sys.stdout.flush()
        time.sleep(0.1)
    time.sleep(0.8)
    sys.stdout.write('\r\n')
    sys.stdout.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--screenshots', type=Path, help='Export raw SVGs for the capture pipeline (requires fonts to view).')
    parser.add_argument('--tour', action='store_true', help='Play the scripted tour in the terminal, then exit.')
    args = parser.parse_args()
    logger.remove()
    if args.tour:
        show_launch()
    with demo_app(attempt_delay=2 if args.tour else 0) as app:
        app.theme = 'textual-dark'
        if args.screenshots or args.tour:

            async def capture_all():
                async with app.run_test(size=SIZE, headless=not args.tour) as pilot:
                    await tour(pilot, args.screenshots, hold=3 if args.tour else 0)

            asyncio.run(capture_all())
        else:
            app.run()


if __name__ == '__main__':
    main()
