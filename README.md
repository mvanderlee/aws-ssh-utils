# AWS SSH Utils

[![Version](https://img.shields.io/pypi/v/aws-ssh-utils.svg)](https://pypi.org/project/aws-ssh-utils/)
[![License](https://img.shields.io/pypi/l/aws-ssh-utils.svg)](#)
[![Supported Python Versions](https://img.shields.io/pypi/pyversions/aws-ssh-utils.svg)](https://pypi.org/project/aws-ssh-utils/)

```shell
uvx aws-ssh-utils

uvx aws-ssh-utils app  # optional - `app` is default.
uvx aws-ssh-utils ec2
uvx aws-ssh-utils emr
uvx aws-ssh-utils emr-all

# Also exposed as `aws_ssh`
uvx --from aws-ssh-utils aws_ssh
```

This allows you to interactively SSH to an EC2 instance, EMR instance, or all EMR instances with TMUX.

It utilizes [questionary](https://pypi.org/project/questionary/) to ask you which instance you want to connect to.

## App

Terminal UI to browse EC2 instances and EMR clusters, with SSM or SSH shells in tabs.
It's the default command, so `aws_ssh` and `aws_ssh -p my-profile` launch it too.

[![Watch the guided AWS SSH demo](https://asciinema.org/a/pwXMGfn3KhiYGDgB.svg)](https://asciinema.org/a/pwXMGfn3KhiYGDgB)


Each connection tries, in order: `~/.ssh/config`, a keyless AWS SSM shell, opkssh (via instance/cluster tags),
the instance's EC2 key found in `~/.ssh`, then your default keys/ssh-agent.
SSM uses `aws ssm start-session --target INSTANCE_ID` with the selected profile and region. It requires the AWS CLI,
`session-manager-plugin`, and Session Manager access to the instance, but no SSH key, SSH server, or inbound port 22.
The shell runs as the Session Manager configured user (usually `ssm-user`); SSH usernames and key options only apply
to SSH connections. The `ec2` and `emr` commands use the same connection order; `emr-all` still uses SSH in tmux.
For SSH connections, unknown host keys are accepted and appended to `~/.ssh/known_hosts`; changed host keys are rejected.

```shell
$ aws_ssh app --help
Usage: aws_ssh app [OPTIONS]

  Browse EC2 instances and EMR clusters, and open SSM or SSH shells in tabs.

Options:
  -p, --profile TEXT          Which AWS profile to use
  -r, --region TEXT           Which AWS region to use
  --scrollback INTEGER RANGE  Lines of scrollback per shell. Defaults to your
                              tmux or Windows Terminal setting, else 1000.
                              [x>=0]
  --help                      Show this message and exit.
```

Scroll back with the mouse wheel or `shift+PgUp`/`shift+PgDn`; typing jumps back to the prompt.
`F5` refreshes the EC2 and EMR lists, `F12` shows/hides the sidebar, `ctrl+w` closes a failed tab, `ctrl+q` quits.
Every other key goes to the focused shell.
Logs are viewable with `textual console`.

Right-click a shell tab and choose **Copy connection command** to copy the command for its successful connection.
SSM commands include the selected AWS profile and region; SSH commands include the username, address, key, and any
tunnel settings used by that tab. SSH-config connections reuse the matching alias. The action is disabled until a
connection succeeds. Copying uses your terminal's clipboard support (OSC 52).
The first entry uses PowerShell syntax on Windows and POSIX shell syntax elsewhere. Additional entries copy commands
for Bash/zsh, PowerShell, or cmd.exe, so key paths and tunnel commands get the quoting required by the destination shell.

Right-click an EC2 instance and choose **Custom SSH options ...** to select an SSH key, private or public IP, and username.

![Custom SSH options with fictional settings](docs/images/custom-ssh.png)

The form selects the instance's matching private key from `~/.ssh` and detects the username from its AMI.
Saved settings appear without waiting for key discovery. A small **Loading config** spinner appears if background loading
takes longer than a moment; discovering additional keys preserves any edits you have already made.
**Connect** opens a shell using those settings directly over SSH.
The first action row contains **Delete** and **Save**, above **Cancel** and **Connect**.
**Save** opens a second dialog with **Save by instance ID** and **Save by name** buttons.
Choose one to save and return to the form without connecting, or press Escape to return without saving.
**Delete** removes the saved entry currently in use and keeps the form open with your edits intact.
Deleting a shared name entry affects all instances with that name in this account and region. Deleting an instance-ID
override can reveal a shared name entry; Delete remains enabled to remove that entry too. It is disabled when no saved entry exists.
Reopening **Custom SSH options ...** preloads the saved settings,
and selecting that host in the sidebar automatically uses them. **Connect** alone uses any edits for that connection
without changing the saved settings. The explicit **Connect via private IP** and **Connect via public IP** menu entries
use SSH connection strategies for the chosen address (SSH config, opkssh, EC2 key, then default keys/agent), skipping SSM.
**Connect via SSM**, the first menu entry, opens only an SSM session, bypassing saved settings and SSH configuration.
It leaves saved settings unchanged and does not fall back to SSH if SSM is unavailable or fails.
To reach an instance through a bastion, select it in the optional **Tunnel** dropdown; open the dropdown and type
to search by name, instance ID, or IP address. Set the bastion's own SSH key, address, and username in the fields
that appear. Its public IP is selected by default, falling back to its private IP. The target keeps its selected
address (usually the private IP). Both hosts authenticate independently using local keys or your SSH agent.
The tab is marked **(tunnel)** and the connection status names the bastion. Closing the shell also closes the tunnel.

Saved connections include the SSH username, key-file path (or default keys/agent), public/private address choice,
and optional tunnel settings. They are scoped to the AWS account and region, so profiles accessing the
same account and region share these preferences. The YAML groups connections by account, then region;
only the group matching the selected profile's resolved AWS account and region is used.

- **Save by instance ID** applies only to that instance.
- **Save by name** applies to the exact, case-sensitive EC2 `Name` tag, including replacement instances with the same name.
  All instances sharing that name reuse the settings; clicking a host still connects to the specific host you selected.
  This option is disabled if the instance has no nonempty `Name` tag.

Instance-ID settings take precedence over name settings. Saving by name updates the existing name entry and removes
any ID override for the current instance; other instances' overrides remain intact. Tunnel hosts are still saved by instance ID.
Addresses come from the current instance list rather than a saved IP;
refresh with `F5` to pick up changes. An unavailable saved address or tunnel produces an error instead of silently
connecting another way. Reopen **Custom SSH options ...** to change the settings, including selecting **No tunnel** to remove a saved tunnel.

Configuration is created on the first successful save, in a UTF-8 YAML file:

| Platform | Location |
| --- | --- |
| Linux (Ubuntu, RHEL, CentOS) | `$XDG_CONFIG_HOME/aws-ssh/config.yaml`, defaulting to `~/.config/aws-ssh/config.yaml` |
| macOS | `~/Library/Application Support/aws-ssh/config.yaml` |
| Windows | `%APPDATA%\aws-ssh\config.yaml` |

For example:

```yaml
version: 1
# Account ID -> region -> saved connections.
accounts:
  "123456789012":
    eu-west-1:
      - name: production-web
        user: ubuntu
        address: private
        key_file: /home/me/.ssh/example.pem
        tunnel:
          instance_id: i-0fedcba9876543210
          user: ec2-user
          address: public
      - instance_id: i-0123456789abcdef0
        user: admin
        address: public
    eu-west-2:
      - name: production-web
        user: ec2-user
        address: private
  "987654321098":
    eu-west-1:
      - name: development-web
        user: ubuntu
        address: public
```

Omit `key_file` to use default keys/SSH agent. Only paths to keys are stored, never their contents.
Each entry uses either `instance_id` or `name`. Keep AWS account IDs quoted so YAML treats them as strings.
To restore automatic connections for a host, remove its matching ID entry and any matching name entry from the
list under its account and region.
Saving preserves unrelated YAML configuration and comments. A failed save leaves the form open without connecting;
an invalid configuration file is reported and is not overwritten.

To keep diagnostics and crash tracebacks in a file, use the global `--log-file` option:

```shell
aws-ssh-utils --log-file ./aws-ssh.log --verbose --profile my-profile
# Also works before an explicit command:
aws-ssh-utils --log-file ./aws-ssh.log ec2 --profile my-profile
```

Alternatively, set `AWS_SSH_LOG_FILE` to the file path. Logs append across runs and rotate at 10 MB,
keeping up to three rotated files. `--verbose` includes debug diagnostics; `--quiet` only suppresses
console logging. File logs include the version, source location, and error tracebacks, without local
variable dumps or a recording of shell input/output.

## EC2

Select an instance from an interactive list. You can filter the instances by name.

```shell
$ aws_auth ec2 --help
Usage: aws_ssh ec2 [OPTIONS]

  Asks user which EC2 instance they want to connect to, then opens an
  interactive SSM or SSH session to the instance

Options:
  -p, --profile TEXT    Which AWS profile to use
  -r, --region TEXT     Which AWS region to use
  -u, --user TEXT       Which user to connect as
  --private / --public  Connect to the instance's private or public IP
  -k, --key-file FILE   Which key file to use to connect
  --scrollback INTEGER RANGE
                        Lines of scrollback per shell. Defaults to your tmux or
                        Windows Terminal setting, else 1000.  [x>=0]
  --help                Show this message and exit.
```

## EMR

Select the EMR cluster, instance group, and instance to connect to.

```shell
$ aws_ssh emr --help
Usage: aws_ssh emr [OPTIONS]

  Asks user which Cluster and EC2 instance they want to connect to, then opens an interactive SSM or SSH session to the instance

Options:
  -p, --profile TEXT    Which AWS profile to use
  -r, --region TEXT     Which AWS region to use
  -u, --user TEXT       Which user to connect as
  --private / --public  Connect to the instance's private or public IP
  -k, --key-file FILE   Which key file to use to connect
  --scrollback INTEGER RANGE
                        Lines of scrollback per shell. Defaults to your tmux or
                        Windows Terminal setting, else 1000.  [x>=0]
  --help                Show this message and exit.
```

## EMR All

Select the EMR cluster to connect to. Then creates a new TMUX session with a window per instance. Each window will have an SSH connection to that instance open.

```shell
$ aws_ssh emr-all --help
Usage: aws_ssh emr-all [OPTIONS]

  Asks user which Cluster and EC2 instance they want to connect to, Then
  prints a tmux cli statement that will open a new session with a window per
  ec2 instance with ssh shell already opened.

Options:
  -p, --profile TEXT    Which AWS profile to use
  -r, --region TEXT     Which AWS region to use
  -u, --user TEXT       Which user to connect as
  --private / --public  Connect to the instance's private or public IP
  -k, --key-file FILE   Which key file to use to connect
  --help                Show this message and exit.
```
