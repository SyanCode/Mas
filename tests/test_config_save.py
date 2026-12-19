"""Writing one section of config.toml keeps everything else."""

import pytest

from mas.config import ConfigError, load_config, save_section
from mas.host import Host

TEXT = """[server]
port = 7070

[deploy]  # where apps live
apps_dir = "/data/apps"
port_min = 9000
letsencrypt_email = "old@example.com"

[cluster]
role = "agent"
"""


def test_a_section_keeps_its_other_keys_and_a_header_with_a_comment_is_found(tmp_path):
    host = Host(str(tmp_path))
    host.write_text("/etc/mas/config.toml", TEXT)
    save_section(host, "deploy", {"letsencrypt_email": "new@example.com"}, "/etc/mas/config.toml")
    cfg = load_config(host, "/etc/mas/config.toml")
    assert cfg.letsencrypt_email == "new@example.com" and cfg.apps_dir == "/data/apps" and cfg.port_min == 9000
    assert cfg.cluster_role == "agent" and cfg.port == 7070
    assert host.read_text("/etc/mas/config.toml").count("[deploy]") == 1


def test_a_broken_file_is_never_written_over(tmp_path):
    host = Host(str(tmp_path))
    host.write_text("/etc/mas/config.toml", "[cluster\nrole = 'agent'\n")
    with pytest.raises(ConfigError):
        save_section(host, "cluster", {"role": "primary"}, "/etc/mas/config.toml")
    assert host.read_text("/etc/mas/config.toml") == "[cluster\nrole = 'agent'\n"
