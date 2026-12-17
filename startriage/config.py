"""Configuration loading and validation for startriage."""

from __future__ import annotations

import os
import tomllib
from collections.abc import Callable
from enum import StrEnum
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Self

import tomli_w
from pydantic import BaseModel, ConfigDict, ValidationError, ValidationInfo, field_validator, model_validator


class UpdateFilter(StrEnum):
    """Controls which bugs are shown based on who last acted on them."""

    theirs = "theirs"  # show only bugs where non-team member acted last
    ours = "ours"  # show only bugs where team member acted last
    all = "all"  # show all bugs regardless of last actor


class LPSubscription(StrEnum):
    """Launchpad subscription types queried in triage mode."""

    packages = "packages"  # structural subscriptions (packages lp_team is subscribed to)
    bugs = "bugs"  # direct bug subscriptions (bugs lp_team is subscribed to)


class AIProvider(StrEnum):
    """LLM backend used for agentic triage."""

    copilot = "copilot"  # GitHub Copilot SDK; GitHub token auth
    openrouter = "openrouter"  # OpenAI-compatible BYOK endpoint


def default_config_path() -> Path:
    """Default config path, respecting snap confinement."""
    # only our own snap: other snaps (e.g. uv) running startriage also set SNAP_USER_DATA
    if os.environ.get("SNAP_NAME") == "startriage" and (snap_data := os.environ.get("SNAP_USER_DATA")):
        return Path(snap_data) / ".config" / "startriage.toml"
    return Path("~/.config/startriage.toml")


DEFAULT_USER_CONFIG = default_config_path()

# Environment variables consulted for AI credentials, in priority order.
# Copilot mirrors the GitHub Copilot SDK's own precedence.
COPILOT_TOKEN_ENV_VARS = ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")
OPENROUTER_KEY_ENV_VARS = ("STARTRIAGE_AI_OPENROUTER_KEY", "OPENROUTER_API_KEY")


def _first_env(names: tuple[str, ...]) -> str | None:
    """Return the first non-empty value among the given environment variables."""
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return None


# There is deliberately no default provider/model: models differ in cost and
# quality, so the user has to pick one knowingly.
AI_SETUP_HINT = f"""\
Choose one of the supported providers ({", ".join(AIProvider)}) and a model id:

  # GitHub Copilot (needs a Copilot-enabled GitHub account)
  startriage config set --ai-provider copilot --ai-model <model>

  # OpenRouter (bring your own key)
  startriage config set --ai-provider openrouter --ai-model <model>

The model id is passed to the provider as is, look it up at:

  https://docs.github.com/copilot/reference/ai-models/supported-models
  https://openrouter.ai/models"""


class ConfigError(Exception):
    """Raised when the configuration cannot be loaded or is invalid."""


class AIConfigError(ConfigError):
    """Raised when the [ai] section is not ready to run an AI session."""


class AIConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # No defaults on purpose — see AI_SETUP_HINT.
    provider: AIProvider | None = None
    model: str | None = None
    # Copilot auth (or rely on COPILOT_GITHUB_TOKEN / GH_TOKEN / GITHUB_TOKEN env).
    github_token: str | None = None
    # OpenRouter (BYOK) auth.
    openrouter_api_key: str | None = None
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    # [ai.tools]: agent tools the user enabled/disabled; None = not chosen yet.
    tools: dict[str, bool] | None = None
    # Ask the model for feedback on the skills (logged and shown in the report).
    suggest_improvements: bool = False

    def resolve_token(self) -> str | None:
        """Return the effective credential for the active provider.

        Config values take precedence over environment variables. Returns ``None``
        when no provider has been chosen yet.
        """
        match self.provider:
            case AIProvider.copilot:
                return self.github_token or _first_env(COPILOT_TOKEN_ENV_VARS)
            case AIProvider.openrouter:
                return self.openrouter_api_key or _first_env(OPENROUTER_KEY_ENV_VARS)
            case _:
                return None

    @model_validator(mode="after")
    def check_ai_ready(self, info: ValidationInfo) -> Self:
        """Validate provider, model and credentials — but only when AI is requested.

        The ``[ai]`` section is optional so non-AI commands (plain ``triage``,
        ``todo``) run without any of it. Ordinary ``load_config`` validation
        therefore skips this check; the AI entry point re-validates with
        ``context={"require_ai": True}`` so an unconfigured or misconfigured
        provider fails before a session starts. Raises :class:`AIConfigError`
        (propagated unwrapped by pydantic, as it is not a ``ValueError``), which
        the CLI turns into a plain error message.
        """
        if not (info.context and info.context.get("require_ai")):
            return self

        if not (self.provider and self.model):
            raise AIConfigError(f"--ai needs [ai] provider and model to be set.\n\n{AI_SETUP_HINT}")

        if self.resolve_token() is not None:
            return self
        match self.provider:
            case AIProvider.copilot:
                raise AIConfigError(
                    "No Copilot credential configured. Run "
                    "'startriage config set --ai-github-token <token>' or set the "
                    "COPILOT_GITHUB_TOKEN environment variable."
                )
            case AIProvider.openrouter:
                raise AIConfigError(
                    "No OpenRouter API key configured. Run "
                    "'startriage config set --ai-openrouter-key <key>' or set the "
                    "OPENROUTER_API_KEY environment variable."
                )
            case _:
                raise RuntimeError("unhandled provider")


class GeneralConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lp_expire_level1_days: int = 60
    lp_expire_level2_days: int = 180
    lp_extended: bool | None = None
    triage_updates: UpdateFilter = UpdateFilter.theirs
    savebugs_dir: Path | None = None
    default_team: str | None = None
    proposed_min_age: int = 4
    github_token: str | None = None
    lp_credentials_file: Path | None = None

    @model_validator(mode="after")
    def expand_paths(self) -> GeneralConfig:
        if self.savebugs_dir is not None:
            self.savebugs_dir = self.savebugs_dir.expanduser()
            if not self.savebugs_dir.is_dir():
                raise ValueError(f"savebugs_dir {self.savebugs_dir!r} is not a directory")
        if self.lp_credentials_file is not None:
            self.lp_credentials_file = self.lp_credentials_file.expanduser()
        return self


class GithubRepoConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str  # org/reponame
    todo_labels: list[str] | None = None
    watch_labels: list[str] | None = None
    ignore_labels: list[str] | None = None

    @classmethod
    def from_str_or_dict(cls, v: object) -> GithubRepoConfig:
        """Allow a plain string "org/repo" as shorthand for {name = "org/repo"}."""
        if isinstance(v, str):
            return cls(name=v)
        return cls.model_validate(v)


class TeamConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lp_team: str | None = None
    lp_todo_tag: str | None = None
    lp_discuss_tag: str | None = None
    lp_freezer_tag: str | None = None
    lp_ignore_packages: list[str] = []
    # source package -> tags; like a Launchpad subscription filter, only bugs of that package
    # carrying any of the tags are triaged (direct bug subscriptions are always kept)
    lp_package_tags: dict[str, list[str]] = {}
    # which lp_team subscriptions triage queries; [] disables subscription search
    lp_subscriptions: list[LPSubscription] = [LPSubscription.packages, LPSubscription.bugs]
    # explicit source packages to triage, combined with lp_subscriptions
    lp_packages: list[str] = []
    discourse_categories: list[str] = []
    discourse_triage_categories: list[str] = []
    github_todo_labels: list[str] | None = None  # overridden by github_repos[*].todo_labels
    github_ignore_labels: list[str] | None = None  # overridden by github_repos[*].ignore_labels
    # TODO: github_watch_labels: list[str] | None = None  # overridden by github_repos[*].watch_labels
    github_repos: list[GithubRepoConfig] = []
    github_team: str | None = None  # org/team-slug, whose activity counts as ours
    proposed_migration_teams: list[str] = []

    @field_validator("github_repos", mode="before")
    @classmethod
    def coerce_github_repos(cls, v: object) -> list[GithubRepoConfig]:
        """Accept both plain strings and dicts/GithubRepoConfig objects."""
        if not isinstance(v, list):
            raise ValueError("github_repos must be a list")
        return [GithubRepoConfig.from_str_or_dict(item) for item in v]

    @field_validator("lp_subscriptions", "lp_packages", "lp_ignore_packages", mode="after")
    @classmethod
    def dedup_list(cls, v: list) -> list:
        return list(dict.fromkeys(v))

    @model_validator(mode="after")
    def check_lp_config(self) -> Self:
        overlap = sorted(set(self.lp_packages) & set(self.lp_ignore_packages))
        if overlap:
            names = ", ".join(overlap)
            raise ValueError(f"lp_packages and lp_ignore_packages overlap: {names}")
        # A team config listing explicit lp_packages without lp_team is package-only
        # unless lp_subscriptions was explicitly requested.
        if self.lp_team is None and self.lp_packages and "lp_subscriptions" not in self.model_fields_set:
            self.lp_subscriptions = []
        return self


class StarTriageConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    general: GeneralConfig = GeneralConfig()
    ai: AIConfig = AIConfig()
    team: dict[str, TeamConfig] = {}
    loaded_paths: list[Path] = []
    searched_paths: list[Path] = []  # user config locations consulted

    def get_team(self, name: str) -> TeamConfig:
        """Return TeamConfig for the named team, raising KeyError if not found."""
        try:
            return self.team[name]
        except KeyError:
            available = ", ".join(sorted(self.team.keys())) or "(none)"
            raise KeyError(f"Unknown team '{name}'. Available teams: {available}") from None

    def show(self) -> str:
        # mode="json" so Path and enum values become plain strings for tomli_w
        data: dict = {"general": {}, "ai": {}, "team": {}}
        for field, value in self.general.model_dump(mode="json", exclude_none=True).items():
            data["general"][field] = value
        for field, value in self.ai.model_dump(mode="json", exclude_none=True).items():
            data["ai"][field] = value
        for team_name, team in self.team.items():
            data["team"][team_name] = team.model_dump(mode="json", exclude_none=True)

        lines: list[str] = []
        for p in self.loaded_paths:
            lines.append(f"# loaded from: {p}")
        missing = [p for p in self.searched_paths if p not in self.loaded_paths]
        if missing:
            lines.append("# no config found, searched:")
            lines.extend(f"#   {p}" for p in missing)
        lines.append("")
        lines.append(tomli_w.dumps(data).rstrip())
        return "\n".join(lines)


def _load_toml(path: Path) -> dict:
    """Load a TOML file, returning empty dict if not found."""
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {path}: {exc}") from exc


def update_user_config(
    updates: dict,
    config_path: Path | None = None,
    *,
    sensitive: bool = False,
) -> Path:
    """Read-modify-write the user config TOML file.

    *updates* is a nested dict merged into the existing config (e.g.
    ``{"general": {"github_token": "ghp_..."}}``).\n
    If *sensitive* is True, file permissions are set to 0o600.

    Returns the resolved path that was written.
    """
    path = (config_path or DEFAULT_USER_CONFIG).expanduser()
    data = _load_toml(path)

    # Shallow-merge each top-level section; None removes an existing key.
    for section, values in updates.items():
        if isinstance(values, dict):
            sec = data.setdefault(section, {})
            for key, val in values.items():
                if val is None:
                    sec.pop(key, None)
                else:
                    sec[key] = val
        else:
            data[section] = values

    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as f:
        tomli_w.dump(data, f)
    if sensitive:
        path.chmod(0o600)
    return path


def _load_defaults(path: Traversable) -> dict:
    """Load the shipped defaults.toml using importlib.resources.

    Works in the git repo, as an installed package, a .deb, or a snap.
    """
    with path.open("rb") as f:
        return tomllib.load(f)


def load_config(user_config_path: Path | None) -> StarTriageConfig:
    """Load and merge defaults with user config, validated via pydantic.

    Merge strategy:
    - [general] keys are merged field-by-field (user overrides defaults)
    - [team.X] sections are merged field-by-field: user values override defaults for
      that team, missing fields fall back to the defaults entry
    - Teams only in defaults remain available; teams only in user config are added
    """
    defaults_path = files("startriage") / "data" / "defaults.toml"
    defaults = _load_defaults(defaults_path)

    path = (user_config_path or DEFAULT_USER_CONFIG).expanduser()
    user = _load_toml(path)
    loaded_paths: list[Path] = [Path(str(defaults_path))]
    if user:
        loaded_paths.append(path)

    user_general = user.get("general", {})
    if "lp_triage_updates" in user_general:
        user_general.setdefault("triage_updates", user_general.pop("lp_triage_updates"))

    merged_general = {**defaults.get("general", {}), **user_general}

    # Merge ai section (user overrides defaults field-by-field)
    merged_ai = {**defaults.get("ai", {}), **user.get("ai", {})}

    # Merge team sections field-by-field so a sparse user section doesn't lose defaults
    default_teams = defaults.get("team", {})
    user_teams = user.get("team", {})
    all_team_names = set(default_teams) | set(user_teams)
    merged_teams = {
        name: {**default_teams.get(name, {}), **user_teams.get(name, {})} for name in all_team_names
    }

    try:
        return StarTriageConfig.model_validate(
            {
                "general": merged_general,
                "ai": merged_ai,
                "team": merged_teams,
                "loaded_paths": loaded_paths,
                "searched_paths": [path],
            }
        )
    except ValidationError as exc:
        problems = "\n".join(f"  {'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
        raise ConfigError(f"invalid config in {path}:\n{problems}") from exc


CONFIG_TEMPLATE_URL = "https://github.com/ubuntu/startriage#configuration"
DEFAULTS_TOML_URL = "https://github.com/ubuntu/startriage/blob/main/startriage/data/defaults.toml"


def _new_team_template(name: str) -> str:
    """Minimal commented TOML block for a newly created team, generated from TeamConfig defaults."""
    header = tomli_w.dumps({"team": {name: {}}}).strip().splitlines()[0]
    sample = TeamConfig(lp_team=name, lp_todo_tag=f"{name}-todo", proposed_migration_teams=[name])
    dumped = tomli_w.dumps(sample.model_dump(mode="json", exclude_none=True)).strip()
    lines = [header, f"# See {DEFAULTS_TOML_URL} for a full example."]
    for line in dumped.splitlines():
        lines.append(f"# {line}")
    return "\n".join(lines) + "\n"


def init_user_config(
    config: StarTriageConfig,
    config_path: Path | None = None,
    *,
    ask: Callable[[str], str] = input,
    say: Callable[[str], None] = print,
) -> Path | None:
    """Interactively pick or create a default team and write the user config file.

    Returns the written path, or ``None`` if cancelled or left unchanged.
    """
    path = (config_path or DEFAULT_USER_CONFIG).expanduser()
    exists = path.exists()
    current = config.general.default_team
    known = sorted(config.team)

    if exists:
        say(f"Existing configuration found at {path}.")
        say("Updating it will rewrite the file and strip comments; other settings are preserved.")

    say("Available teams:")
    for i, name in enumerate(known, 1):
        marker = " (current default)" if name == current else ""
        say(f"  {i}. {name}{marker}")
    if current is not None:
        say(
            f"Enter a number, a new team name, '{NO_TEAM}' to clear the default, "
            f"or press Enter to keep {current!r}:"
        )
    else:
        say(f"Enter a number to pick an existing team, a new team name, or press Enter/'{NO_TEAM}' for none:")

    try:
        raw = ask("Team: ").strip()
    except (EOFError, KeyboardInterrupt):
        say("Cancelled, nothing saved.")
        return None

    team_name: str | None
    if raw == "":
        team_name = current
        if exists:
            say(f"Keeping existing configuration at {path} unchanged.")
            return None
    elif raw.lower() == NO_TEAM:
        team_name = None
    elif raw.isdigit() and 1 <= int(raw) <= len(known):
        team_name = known[int(raw) - 1]
    else:
        team_name = raw

    is_new = team_name is not None and team_name not in config.team
    if exists:
        if team_name == current and not is_new:
            desc = repr(current) if current is not None else "unset"
            say(f"Default team is already {desc}; leaving {path} unchanged.")
            return None
        update_user_config({"general": {"default_team": team_name}}, config_path=path)
        if is_new and team_name is not None:
            with open(path, "a", encoding="utf-8") as f:
                f.write("\n" + _new_team_template(team_name))
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            f"# startriage user configuration — see {CONFIG_TEMPLATE_URL}",
            f"# Built-in defaults and full reference: {DEFAULTS_TOML_URL}",
            "",
            "[general]",
        ]
        if team_name is not None:
            lines.append(tomli_w.dumps({"default_team": team_name}).strip())
        else:
            lines.append('# default_team = "my-team"  # unset = no team config applied')
        text = "\n".join(lines) + "\n"
        if is_new and team_name is not None:
            text += "\n" + _new_team_template(team_name)
        path.write_text(text, encoding="utf-8")

    say(f"\nConfiguration written to {path}")
    if team_name is None:
        say("No default team set — triage/todo will run without a team config (logged-in accounts or -p).")
    elif is_new:
        say(f"Added template section [team.{team_name}] — edit it to configure packages, tags, and sources.")
    else:
        say(f"Default team set to {team_name!r}.")
    say(f"\nEdit {path} to customize settings; see the full reference at:\n  {CONFIG_TEMPLATE_URL}")
    say(
        "Team configs are easy to share with colleagues, and the startriage maintainers "
        "welcome pull requests upstreaming team configs into defaults.toml."
    )
    return path


NO_TEAM = "none"


def resolve_team_name(team_arg: str | None, config: StarTriageConfig) -> str | None:
    """Determine which team to use, or ``None`` when no team config is applied.

    Priority:
    1. Explicit -t/--team argument (``"none"`` disables any configured default_team)
    2. general.default_team in config
    3. ``None`` (no team config applied)
    """
    if team_arg is not None:
        if team_arg.lower() == NO_TEAM:
            return None
        if not team_arg:
            raise ConfigError("team name cannot be empty (use '-t none' for no team)")
        config.get_team(team_arg)
        return team_arg
    default = config.general.default_team
    if default and default.lower() != NO_TEAM:
        config.get_team(default)
        return default
    return None
