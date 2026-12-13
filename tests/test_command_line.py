import json
import os
import shlex
import subprocess
import sys

import pytest

from aws_ssh_utils.command_line import connection_command, join_command
from aws_ssh_utils.connection import ssh_command


@pytest.mark.parametrize('shell', ['posix', 'powershell', 'cmd'])
def test_ssm_command_keeps_profile_and_region(shell):
    command = 'aws ssm start-session --target i-123 --profile production --region eu-west-1'
    assert connection_command(command, shell) == command


def test_posix_command_round_trips_key_paths():
    args = ['ssh', '-i', "/keys/O'Brien $key.pem", 'ubuntu@10.0.0.1']
    assert shlex.split(connection_command(shlex.join(args), 'posix')) == args


def test_powershell_quotes_literal_key_paths():
    assert connection_command(shlex.join(['ssh', '-i', "/keys/O'Brien $key.pem", 'ubuntu@10.0.0.1']), 'powershell') == (
        "ssh -i '/keys/O''Brien $key.pem' ubuntu@10.0.0.1"
    )


@pytest.mark.parametrize('shell', ['powershell', 'cmd'])
def test_opkssh_reconnect_only_runs_after_successful_login(shell):
    command = 'opkssh login --provider issuer,client -i /key && ssh -i /key ubuntu@10.0.0.1'
    rendered = connection_command(command, shell)
    if shell == 'powershell':
        assert rendered == (
            'opkssh login --provider issuer,client -i /key\nif ($LASTEXITCODE -eq 0) {\nssh -i /key ubuntu@10.0.0.1\n}'
        )
    else:
        assert rendered == command


@pytest.mark.parametrize('shell', ['posix', 'powershell', 'cmd'])
def test_tunnel_command_preserves_both_keys_and_uses_literal_destination(shell):
    command = ssh_command(
        'ubuntu',
        '10.0.0.1',
        ['/keys/target key.pem'],
        proxy=['ssh', '-i', '/keys/jump key.pem', '-W', '%h:%p', 'admin@1.2.3.4'],
    )
    rendered = connection_command(command, shell)
    assert '%h:%p' not in rendered
    assert '10.0.0.1:22' in rendered
    assert '/keys/target key.pem' in rendered
    assert '/keys/jump key.pem' in rendered
    assert 'admin@1.2.3.4' in rendered


@pytest.mark.parametrize('value', ['%SECRET%', '!SECRET!', 'line\nbreak', 'ProxyCommand=ssh -i "a & b.pem" host'])
def test_cmd_rejects_arguments_it_would_expand(value):
    with pytest.raises(ValueError, match=r'cmd\.exe may expand'):
        join_command(['ssh', '-i', value, 'host'], 'cmd')


@pytest.mark.skipif(os.name != 'nt', reason='Native Windows shell argument parsing')
@pytest.mark.parametrize('shell', ['powershell', 'cmd'])
@pytest.mark.parametrize('proxy', [False, True])
def test_windows_shells_pass_exact_arguments_to_native_program(shell, proxy):
    args = ['-i', r"C:\Keys\O'Brien $key.pem", 'ubuntu@10.0.0.1']
    if proxy:
        args[:0] = ['-o', 'ProxyCommand=ssh -i "C:/Keys/jump key.pem" -W 10.0.0.1:22 admin@1.2.3.4']
    # A local Python process stands in for SSH; no connection or keys are used.
    command = join_command([sys.executable, '-c', 'import json,sys;print(json.dumps(sys.argv[1:]))', *args], shell)
    if shell == 'powershell':
        result = subprocess.run(['powershell', '-NoProfile', '-Command', command], capture_output=True, text=True, timeout=10)  # noqa: S603,S607
    else:
        result = subprocess.run(command, shell=True, capture_output=True, text=True, timeout=10)  # noqa: S602
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == args
