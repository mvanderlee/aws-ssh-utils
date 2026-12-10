"""Per-user connection preferences, stored in the platform's configuration directory."""

import os
import tempfile
from dataclasses import asdict, dataclass
from io import StringIO
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from platformdirs import user_config_path
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap
from ruamel.yaml.error import YAMLError

from aws_ssh_utils.connection import Target
from aws_ssh_utils.ec2_utils import ec2_name, ec2_name_tag

if TYPE_CHECKING:
    from mypy_boto3_ec2.type_defs import InstanceTypeDef


class ConfigError(ValueError):
    """Configuration could not be read, validated or saved."""


@dataclass(frozen=True)
class ConnectionSettings:
    instance_id: str | None
    user: str
    address: Literal['private', 'public'] = 'private'
    key_file: str | None = None
    tunnel: 'ConnectionSettings | None' = None
    name: str | None = None

    @classmethod
    def from_dict(cls, value: object, *, allow_tunnel: bool = True) -> 'ConnectionSettings':
        if not isinstance(value, dict):
            raise ConfigError('Connection settings must be a mapping.')
        instance_id = value.get('instance_id')
        name = value.get('name')
        for field, identifier in (('instance_id', instance_id), ('name', name)):
            if identifier is not None and (not isinstance(identifier, str) or not identifier.strip()):
                raise ConfigError(f'A saved connection {field} must be a nonempty string.')
        if (instance_id is None) == (name is None):
            raise ConfigError('A saved connection must have exactly one of instance_id or name.')
        if not allow_tunnel and name is not None:
            raise ConfigError('Tunnel settings must use an instance_id.')
        label = instance_id or name
        user = value.get('user')
        address = value.get('address', 'private')
        key_file = value.get('key_file')
        if not isinstance(user, str) or not user or any(char.isspace() for char in user):
            raise ConfigError(f'{label}: enter an SSH username without spaces.')
        if address not in ('private', 'public'):
            raise ConfigError(f'{label}: address must be "private" or "public".')
        if key_file is not None and (not isinstance(key_file, str) or not key_file):
            raise ConfigError(f'{label}: key_file must be a nonempty path.')
        tunnel = None
        if 'tunnel' in value:
            if not allow_tunnel:
                raise ConfigError('Only one tunnel is supported.')
            tunnel = cls.from_dict(value['tunnel'], allow_tunnel=False)
            if (instance_id and tunnel.instance_id == instance_id) or (name and tunnel.name == name):
                raise ConfigError('An instance cannot tunnel through itself.')
        return cls(instance_id, user, address, key_file, tunnel, name)

    def resolve(self, instances: 'list[InstanceTypeDef]', instance_id: str | None = None) -> Target:
        """Use the latest discovered addresses, never an IP saved in a previous run."""
        matches = [
            i
            for i in instances
            if (i.get('InstanceId') == self.instance_id if self.instance_id else ec2_name_tag(i) == self.name)
            and (instance_id is None or i.get('InstanceId') == instance_id)
        ]
        label = self.instance_id or self.name
        if not matches:
            raise ConfigError(f'Saved connection instance {label} is unavailable. Edit its custom connection.')
        if len(matches) > 1:
            raise ConfigError(f'Multiple instances match {label}. Select a specific instance.')
        instance = matches[0]
        ip = instance.get('PublicIpAddress' if self.address == 'public' else 'PrivateIpAddress', '')
        if not ip:
            raise ConfigError(f'{label} has no {self.address} IP address. Edit its custom connection.')
        tunnel = self.tunnel.resolve(instances) if self.tunnel else None
        if tunnel and tunnel.instance_id == instance.get('InstanceId'):
            raise ConfigError('An instance cannot tunnel through itself.')
        return Target(
            instance_id=instance.get('InstanceId', ''),
            ip=ip,
            user=self.user,
            key_file=self.key_file,
            aliases=(ec2_name(instance),),
            ssh_only=True,
            tunnel=tunnel,
        )


def config_path() -> Path:
    return user_config_path('aws-ssh', appauthor=False, roaming=True) / 'config.yaml'


def yaml_format() -> YAML:
    """Round-trip YAML preserves user comments and never constructs Python objects."""
    yaml = YAML(typ='rt')
    yaml.preserve_quotes = True
    yaml.indent(mapping=2, sequence=4, offset=2)
    return yaml


class ConnectionStore:
    def __init__(self, path: Path | None = None, *, account: str = '', region: str = ''):
        self.path = path if path is not None else config_path()
        self.account = account
        self.region = region

    def _read(self) -> dict:
        try:
            content = self.path.read_text(encoding='utf-8')
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeError) as exc:
            raise ConfigError(f'Could not read {self.path}: {exc}') from exc
        else:
            try:
                document = yaml_format().load(content)
            except YAMLError as exc:
                problem = getattr(exc, 'problem', None) or str(exc).splitlines()[0]
                mark = getattr(exc, 'problem_mark', None)
                location = f' at line {mark.line + 1}' if mark is not None else ''
                raise ConfigError(f'Could not read {self.path}: {problem}{location}.') from exc
            if document is None:
                document = {}
        if not isinstance(document, dict):
            raise ConfigError(f'Expected a configuration mapping in {self.path}.')
        if getattr(getattr(document, 'tag', None), 'value', None) not in (None, 'tag:yaml.org,2002:map'):
            raise ConfigError(f'Unsupported YAML tag in {self.path}.')
        version = document.get('version', 1)
        if version != 1:
            raise ConfigError(f'Unsupported configuration version in {self.path}.')
        return document

    def _connections(self, document: dict, account: str, region: str, *, create: bool = False) -> list[dict]:
        """Visit only the selected account and region, leaving other scopes untouched."""
        section = document
        for key in ('accounts', account):
            if key not in section:
                if not create:
                    return []
                section[key] = {}
            section = section[key]
            if not isinstance(section, dict):
                raise ConfigError(f'Expected a mapping for {key!r} in {self.path}.')
        if create and region not in section:
            section[region] = []
        entries = section.get(region, [])
        if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
            raise ConfigError(f'Expected a list of connections for account {account}, region {region} in {self.path}.')
        return entries

    def get(self, instance_id: str, name: str | None = None) -> ConnectionSettings | None:
        entries = self._connections(self._read(), self.account, self.region)
        # Explicit instance preferences always take precedence over shared name preferences.
        for field, value in (('instance_id', instance_id), ('name', name)):
            if value:
                for entry in entries:
                    if entry.get(field) == value:
                        return ConnectionSettings.from_dict(entry)
        return None

    def save(self, settings: ConnectionSettings, *, replace_instance_id: str | None = None) -> None:
        document = self._read()
        document['version'] = 1
        entries = self._connections(document, self.account, self.region, create=True)
        if settings.name and replace_instance_id:
            # Choosing to share this host's settings replaces its old ID override, not other hosts' overrides.
            for index in reversed(range(len(entries))):
                if entries[index].get('instance_id') == replace_instance_id:
                    del entries[index]
        field = 'name' if settings.name else 'instance_id'
        value = settings.name or settings.instance_id
        entry = next((entry for entry in entries if entry.get(field) == value), None)
        if entry is None:
            entries.append({})
            entry = entries[-1]

        def without_none(values: dict) -> dict:
            return {
                key: without_none(value) if isinstance(value, dict) else value
                for key, value in values.items()
                if value is not None
            }

        values = {field: value, **without_none(asdict(settings))}
        ConnectionSettings.from_dict(values)
        for key in ('instance_id' if field == 'name' else 'name', 'key_file', 'tunnel'):
            if key in entry:
                del entry[key]
        entry.update(values)
        self._write(document)

    def delete(self, settings: ConnectionSettings) -> None:
        """Remove this ID or shared name entry only in the selected account and region."""
        document = self._read()
        entries = self._connections(document, self.account, self.region)
        field = 'name' if settings.name else 'instance_id'
        value = settings.name or settings.instance_id
        indexes = [index for index, entry in enumerate(entries) if entry.get(field) == value]
        if not indexes:
            return
        for index in reversed(indexes):
            del entries[index]
        self._write(document)

    def _write(self, document: dict) -> None:
        temporary = None
        try:
            if not isinstance(document, CommentedMap):
                document = CommentedMap(document)
            output = StringIO()
            yaml_format().dump(document, output)
            comment = 'Account ID -> region -> saved connections.'
            if f'# {comment}' not in output.getvalue().splitlines():
                document.yaml_set_comment_before_after_key('accounts', before=comment)
                output = StringIO()
                yaml_format().dump(document, output)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # A same-directory temporary file keeps replacement atomic on all supported OSes.
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(output.getvalue())
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        except (OSError, UnicodeError, YAMLError) as exc:
            raise ConfigError(f'Could not save {self.path}: {exc}') from exc
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
