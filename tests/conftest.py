import pytest


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    """Tests must never load or overwrite the user's saved connections."""
    monkeypatch.setattr('aws_ssh_utils.config.config_path', lambda: tmp_path / 'config.yaml')
