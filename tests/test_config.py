"""Tests for startriage.config."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from startriage.config import (
    AIConfig,
    AIConfigError,
    AIProvider,
    ConfigError,
    LPSubscription,
    init_user_config,
    load_config,
    resolve_team_name,
    update_user_config,
)


def _write_toml(tmp_path: Path, content: str) -> Path:
    p = tmp_path / "startriage.toml"
    p.write_text(textwrap.dedent(content))
    return p


def test_load_defaults_only(tmp_path):
    """load_config with no user file still returns built-in ubuntu-server team."""
    config = load_config(tmp_path / "nonexistent.toml")
    assert "ubuntu-server" in config.team
    team = config.team["ubuntu-server"]
    assert team.lp_team == "ubuntu-server"
    assert team.lp_todo_tag == "server-todo"
    assert team.lp_discuss_tag == "server-triage-discuss"
    assert "cloud-init" in team.lp_ignore_packages


def test_general_override(tmp_path):
    bugs_dir = tmp_path / "savebugs"
    bugs_dir.mkdir()
    p = _write_toml(
        tmp_path,
        f"""\
        [general]
        lp_extended = true
        savebugs_dir = "{bugs_dir}"
        """,
    )
    config = load_config(p)
    assert config.general.lp_extended is True
    assert config.general.savebugs_dir == bugs_dir


def test_show_serializes_paths(tmp_path):
    """savebugs_dir is a Path; show() must render it as a TOML string."""
    bugs_dir = tmp_path / "savebugs"
    bugs_dir.mkdir()
    p = _write_toml(
        tmp_path,
        f"""\
        [general]
        savebugs_dir = "{bugs_dir}"
        """,
    )
    out = load_config(p).show()
    assert f'savebugs_dir = "{bugs_dir}"' in out
    assert "no config" not in out


def test_show_without_user_config(tmp_path):
    """Without a user config file, show() says so and lists the searched path."""
    missing = tmp_path / "nonexistent.toml"
    out = load_config(missing).show()
    assert "# no config found, searched:" in out
    assert f"#   {missing}" in out


def test_team_override_replaces_ignore_list(tmp_path):
    p = _write_toml(
        tmp_path,
        """\
        [team.ubuntu-server]
        lp_team = "ubuntu-server"
        lp_todo_tag = "server-todo"
        lp_ignore_packages = []
        discourse_categories = ["project/server"]
        github_repos = []
        """,
    )
    config = load_config(p)
    assert config.team["ubuntu-server"].lp_ignore_packages == []


def test_custom_team_added(tmp_path):
    p = _write_toml(
        tmp_path,
        """\
        [team.ubuntu-desktop]
        lp_team = "ubuntu-desktop"
        lp_todo_tag = "desktop-todo"
        lp_ignore_packages = []
        discourse_categories = ["desktop"]
        github_repos = []
        """,
    )
    config = load_config(p)
    assert "ubuntu-desktop" in config.team
    assert config.team["ubuntu-desktop"].lp_discuss_tag is None
    assert "ubuntu-server" in config.team  # defaults still present


def test_get_team_known(tmp_path):
    config = load_config(tmp_path / "nonexistent.toml")
    team = config.get_team("ubuntu-server")
    assert team.lp_team == "ubuntu-server"


def test_get_team_unknown(tmp_path):
    config = load_config(tmp_path / "nonexistent.toml")
    with pytest.raises(KeyError, match="ubuntu-bogus"):
        config.get_team("ubuntu-bogus")


def test_lp_triage_updates_renamed(tmp_path):
    p = _write_toml(
        tmp_path,
        """\
        [general]
        lp_triage_updates = "all"
        """,
    )
    assert load_config(p).general.triage_updates == "all"


def test_invalid_triage_updates_filter(tmp_path):
    p = _write_toml(
        tmp_path,
        """\
        [general]
        triage_updates = "invalid_value"
        """,
    )
    with pytest.raises(ConfigError):
        load_config(p)


def test_extra_field_rejected(tmp_path):
    p = _write_toml(
        tmp_path,
        """\
        [general]
        typo_field = true
        """,
    )
    with pytest.raises(ConfigError):
        load_config(p)


def test_github_token_config(tmp_path):
    p = _write_toml(
        tmp_path,
        """\
        [general]
        github_token = "ghp_secret"
        """,
    )
    config = load_config(p)
    assert config.general.github_token == "ghp_secret"


def test_ai_no_defaults(tmp_path):
    """No [ai] section leaves provider/model unset."""
    config = load_config(tmp_path / "nonexistent.toml")
    assert config.ai.provider is None
    assert config.ai.model is None
    assert config.ai.resolve_token() is None
    assert config.ai.openrouter_base_url == "https://openrouter.ai/api/v1"


def test_ai_override(tmp_path):
    p = _write_toml(
        tmp_path,
        """\
        [ai]
        provider = "openrouter"
        model = "anthropic/claude-3.5-sonnet"
        openrouter_api_key = "or_secret"
        """,
    )
    config = load_config(p)
    assert config.ai.provider is AIProvider.openrouter
    assert config.ai.model == "anthropic/claude-3.5-sonnet"
    assert config.ai.openrouter_api_key == "or_secret"


def test_ai_invalid_provider(tmp_path):
    p = _write_toml(
        tmp_path,
        """\
        [ai]
        provider = "bogus"
        """,
    )
    with pytest.raises(
        ConfigError, match=rf"invalid config in {p}:\n  ai.provider: Input should be 'copilot'"
    ):
        load_config(p)


def test_invalid_toml(tmp_path):
    p = _write_toml(tmp_path, "[general\n")
    with pytest.raises(ConfigError, match=f"invalid TOML in {p}"):
        load_config(p)


def test_ai_extra_field_rejected(tmp_path):
    p = _write_toml(
        tmp_path,
        """\
        [ai]
        typo_field = true
        """,
    )
    with pytest.raises(ConfigError):
        load_config(p)


def test_ai_resolve_token_prefers_config(tmp_path, monkeypatch):
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "env_token")
    p = _write_toml(
        tmp_path,
        """\
        [ai]
        provider = "copilot"
        github_token = "cfg_token"
        """,
    )
    config = load_config(p)
    assert config.ai.resolve_token() == "cfg_token"


def test_ai_resolve_token_from_env(tmp_path, monkeypatch):
    for var in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GH_TOKEN", "env_token")
    p = _write_toml(
        tmp_path,
        """\
        [ai]
        provider = "copilot"
        """,
    )
    assert load_config(p).ai.resolve_token() == "env_token"


@pytest.mark.parametrize("ai", ["", 'provider = "copilot"', 'model = "m"', 'provider = "copilot"\nmodel=""'])
def test_ai_unconfigured_backend_explains_setup(tmp_path, ai):
    config = load_config(_write_toml(tmp_path, f"[ai]\n{ai}\n"))
    with pytest.raises(AIConfigError, match=r"\[ai\] provider and model") as exc:
        AIConfig.model_validate(config.ai.model_dump(), context={"require_ai": True})
    message = str(exc.value)
    assert "copilot, openrouter" in message
    assert "startriage config set --ai-provider copilot --ai-model" in message


def test_ai_check_token_copilot_missing(tmp_path, monkeypatch):
    for var in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    p = _write_toml(
        tmp_path,
        """\
        [ai]
        provider = "copilot"
        model = "a-copilot-model"
        """,
    )
    config = load_config(p)
    with pytest.raises(AIConfigError, match="No Copilot credential"):
        AIConfig.model_validate(config.ai.model_dump(), context={"require_ai": True})


def test_ai_check_token_openrouter_missing(tmp_path, monkeypatch):
    for var in ("STARTRIAGE_AI_OPENROUTER_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    p = _write_toml(
        tmp_path,
        """\
        [ai]
        provider = "openrouter"
        model = "vendor/a-model"
        """,
    )
    config = load_config(p)
    with pytest.raises(AIConfigError, match="No OpenRouter API key"):
        AIConfig.model_validate(config.ai.model_dump(), context={"require_ai": True})


def test_ai_check_token_skipped_without_context(tmp_path, monkeypatch):
    # Non-AI commands validate AIConfig on every load; without the require_ai
    # context neither the missing-backend nor the missing-credential check fires.
    for var in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    config = load_config(tmp_path / "nonexistent.toml")
    assert config.ai.resolve_token() is None


def test_ai_secret_written_with_restricted_perms(tmp_path):
    path = tmp_path / "startriage.toml"
    update_user_config(
        {"ai": {"openrouter_api_key": "or_secret"}},
        config_path=path,
        sensitive=True,
    )
    assert load_config(path).ai.openrouter_api_key == "or_secret"
    assert (path.stat().st_mode & 0o777) == 0o600


@pytest.mark.parametrize(
    "lines, expected_subs, expected_pkgs",
    [
        ('lp_team = "t"\nlp_todo_tag = "todo"', [LPSubscription.packages, LPSubscription.bugs], []),
        ('lp_team = "t"\nlp_subscriptions = ["bugs"]', [LPSubscription.bugs], []),
        ('lp_team = "t"\nlp_subscriptions = []\nlp_packages = ["linux", "linux"]', [], ["linux"]),
        (
            'lp_team = "t"\nlp_packages = ["apparmor", "linux"]',
            [LPSubscription.packages, LPSubscription.bugs],
            ["apparmor", "linux"],
        ),
        ('lp_packages = ["linux"]', [], ["linux"]),
        (
            'lp_packages = ["linux"]\nlp_subscriptions = ["bugs"]',
            [LPSubscription.bugs],
            ["linux"],
        ),
    ],
)
def test_lp_subscriptions_and_packages(tmp_path, lines, expected_subs, expected_pkgs):
    path = _write_toml(tmp_path, f"[team.t]\n{lines}\n")
    team = load_config(path).get_team("t")
    assert team.lp_subscriptions == expected_subs
    assert team.lp_packages == expected_pkgs


def test_lp_packages_ignore_overlap_error(tmp_path):
    path = _write_toml(
        tmp_path, '[team.t]\nlp_team = "t"\nlp_packages = ["linux"]\nlp_ignore_packages = ["linux"]\n'
    )
    with pytest.raises(ConfigError, match="overlap: linux"):
        load_config(path)


def test_resolve_team_name_none_without_default(tmp_path):
    cfg = load_config(tmp_path / "nonexistent.toml")
    assert resolve_team_name(None, cfg) is None
    assert resolve_team_name("ubuntu-server", cfg) == "ubuntu-server"

    cfg_with_default = load_config(_write_toml(tmp_path, '[general]\ndefault_team = "ubuntu-server"\n'))
    assert resolve_team_name(None, cfg_with_default) == "ubuntu-server"
    assert resolve_team_name("none", cfg_with_default) is None
    assert resolve_team_name("NONE", cfg_with_default) is None
    with pytest.raises(ConfigError, match="-t none"):
        resolve_team_name("", cfg_with_default)
    with pytest.raises(KeyError, match="bogus"):
        resolve_team_name("bogus", cfg_with_default)


def test_init_user_config_existing_team(tmp_path):
    path = tmp_path / "startriage.toml"
    cfg = load_config(path)
    out: list[str] = []
    written = init_user_config(cfg, config_path=path, ask=lambda _p: "1", say=out.append)
    assert written == path
    loaded = load_config(path)
    assert loaded.general.default_team == "ubuntu-server"
    assert any("upstream" in line for line in out)


def test_init_user_config_new_team(tmp_path):
    path = tmp_path / "startriage.toml"
    cfg = load_config(path)
    written = init_user_config(cfg, config_path=path, ask=lambda _p: "ubuntu-security", say=lambda _: None)
    assert written == path
    loaded = load_config(path)
    assert loaded.general.default_team == "ubuntu-security"
    assert "ubuntu-security" in loaded.team


def test_init_user_config_no_default_team(tmp_path):
    path = tmp_path / "startriage.toml"
    cfg = load_config(path)
    written = init_user_config(cfg, config_path=path, ask=lambda _p: "", say=lambda _: None)
    assert written == path
    loaded = load_config(path)
    assert loaded.general.default_team is None

    # Re-running init on an existing file with comments: blank Enter keeps it untouched (including comments)
    path.write_text('# keep me\n[general]\ndefault_team = "ubuntu-server"\n', encoding="utf-8")
    out: list[str] = []
    assert init_user_config(load_config(path), config_path=path, ask=lambda _p: "", say=out.append) is None
    assert "# keep me" in path.read_text(encoding="utf-8")
    assert load_config(path).general.default_team == "ubuntu-server"
    assert any("Existing configuration" in line for line in out)

    # Picking the already-active default also leaves the file untouched
    assert (
        init_user_config(load_config(path), config_path=path, ask=lambda _p: "1", say=lambda _: None) is None
    )
    assert "# keep me" in path.read_text(encoding="utf-8")

    # Answering "none" explicitly clears default_team
    assert (
        init_user_config(load_config(path), config_path=path, ask=lambda _p: "none", say=lambda _: None)
        == path
    )
    assert load_config(path).general.default_team is None
    assert "none" not in load_config(path).team

    # Answering "none" when already unset leaves the file untouched
    path.write_text("# still here\n[general]\n", encoding="utf-8")
    assert (
        init_user_config(load_config(path), config_path=path, ask=lambda _p: "none", say=lambda _: None)
        is None
    )
    assert "# still here" in path.read_text(encoding="utf-8")
