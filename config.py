import tomllib
import json
import os
import tempfile
import shutil
from pathlib import Path
from dataclasses import asdict, dataclass, field, fields, is_dataclass
from typing import List, Optional
import sys

# Suggested models, best general choice first. Checked against the providers' documentation on 2026-12-31.
SUGGESTED_MODELS = {
    "ollama": ["qwen3:8b", "llama3.1:8b", "deepseek-coder:1.3b"],
    "gemini": ["gemini-helium", "gemini-4-neon", "gemini-4-carbon"],
    "anthropic": ["claude-sonnet-5-6", "claude-opus-5-6", "claude-haiku-5-5"],
}
# Former defaults that the providers have retired. Only these exact names are replaced.
RETIRED_MODELS = {
    "gemini": {"gemini-1.5-pro", "gemini-1.5-flash", "gemini-2.0-flash"},
    "anthropic": {"claude-3-5-sonnet-20240620", "claude-3-opus-20240229", "claude-3-haiku-20240307"},
    "openrouter": {"claude-3-5-sonnet-20240620"},  # Never was an OpenRouter ID.
}


class ConfigError(Exception):
    """The configuration file cannot be used. The message tells the user what to fix."""

def _folder(variable: str, default: Path) -> Path:
    """A folder from the environment. Empty or relative values would put API keys in the open project."""
    value = os.environ.get(variable, "")
    return Path(value) if value and Path(value).is_absolute() else default

# Config for CLI
def get_app_dir() -> Path:
    frozen = getattr(sys, 'frozen', False)
    legacy = Path(sys.executable if frozen else __file__).parent.absolute()
    # Preserve existing installations and editable source checkouts.
    if (legacy / "tukicode.toml").exists() or (not frozen and (legacy / ".git").is_dir()):
        return legacy
    # Installed packages/binaries may live in read-only directories.
    if sys.platform == "win32":
        root = _folder("LOCALAPPDATA", Path.home() / "AppData" / "Local") / "TukiCode"
    else:
        root = _folder("XDG_CONFIG_HOME", Path.home() / ".config") / "tukicode"
    root.mkdir(parents=True, exist_ok=True)
    return root

# Config for Ollama
@dataclass
class ModelConfig:
    name: str = "deepseek-coder:1.3b"
    provider: str = "ollama"
    temperature: float = 0.2
    max_tokens: int = 8192  # Longest reply; a file has to fit in one
    context_window: int = 32768

# Config for Agent autonomy
@dataclass
class AgentConfig:
    risk_level: str = "high"  # Tools above this level are blocked; autonomy_level controls confirmations
    autonomy_level: str = "low"
    max_steps: int = 20  # Model requests per turn
    animations: bool = True  # False keeps the mascot still
    stream: bool = True


@dataclass
class HistoryConfig:
    save_conversations: bool = True

@dataclass
class OpenClawConfig:
    enabled: bool = False

# Config for OpenRouter if want to use it OpenRouter instead of Ollama
@dataclass
class OpenRouterConfig:
    enabled: bool = False
    api_key: str = ""
    models: List[str] = field(default_factory=list)
    model: str = ""

@dataclass
class GeminiConfig:
    enabled: bool = False
    api_key: str = ""
    model: str = SUGGESTED_MODELS["gemini"][0]
    models: List[str] = field(default_factory=lambda: list(SUGGESTED_MODELS["gemini"]))

@dataclass
class AnthropicConfig:
    enabled: bool = False
    api_key: str = ""
    model: str = SUGGESTED_MODELS["anthropic"][0]
    models: List[str] = field(default_factory=lambda: list(SUGGESTED_MODELS["anthropic"]))

# Config for Integrations
@dataclass
class IntegrationsConfig:
    openclaw: OpenClawConfig = field(default_factory=OpenClawConfig)


@dataclass
class Config:
    model: ModelConfig = field(default_factory=ModelConfig)
    agent: AgentConfig = field(default_factory=AgentConfig)
    history: HistoryConfig = field(default_factory=HistoryConfig)
    integrations: IntegrationsConfig = field(default_factory=IntegrationsConfig)
    openrouter: OpenRouterConfig = field(default_factory=OpenRouterConfig)
    gemini: GeminiConfig = field(default_factory=GeminiConfig)
    anthropic: AnthropicConfig = field(default_factory=AnthropicConfig)
    setup_completed: bool = False

    def __post_init__(self):
        self._temporary = {}  # (section, name) -> (value for this session, saved value)
        self.notices = []     # Changes made while loading, to tell the user.

    def save(self):
        save_config(self)

    def override(self, section: str, name: str, value):
        """Use a value in this session only, for example from --risk."""
        self._temporary[section, name] = (value, getattr(getattr(self, section), name))
        setattr(getattr(self, section), name, value)

    def change(self, section: str, name: str, value):
        """Change and save a value. If it cannot be saved, keep the previous one."""
        target, temporary = getattr(self, section), self._temporary.pop((section, name), None)
        previous = getattr(target, name)
        setattr(target, name, value)
        try:
            self.save()
        except OSError:
            setattr(target, name, previous)
            if temporary:
                self._temporary[section, name] = temporary
            raise

_config_instance: Optional[Config] = None

def _read_section(kind, data, name: str):
    """Build a settings section, checking the type of every value."""
    if not isinstance(data, dict):
        raise ConfigError(f"[{name}] must be a section with settings.")
    values = {}
    for item in fields(kind):
        if item.name not in data:
            continue
        value, label = data[item.name], f"{name}.{item.name}" if name else item.name
        if is_dataclass(item.type):
            values[item.name] = _read_section(item.type, value, label)
            continue
        wanted = item.type if isinstance(item.type, type) else list
        if wanted is float and type(value) is int:
            value = float(value)
        if type(value) is not wanted or (wanted is list and not all(isinstance(v, str) for v in value)):
            expected = {int: "a whole number", float: "a number", bool: "true or false", str: "text in quotes",
                        list: "a list of texts"}[wanted]
            raise ConfigError(f"{label} must be {expected}, not {value!r}.")
        values[item.name] = value
    return kind(**values)


def _replace_retired_models(config: Config):
    for provider, retired in RETIRED_MODELS.items():
        section, suggested = getattr(config, provider), SUGGESTED_MODELS.get(provider, [""])
        if section.models and retired.issuperset(section.models):
            section.models = [m for m in suggested if m]
        if section.model in retired:
            section.model = suggested[0]
        if config.model.provider == provider and config.model.name in retired and suggested[0]:
            config.notices.append(f"{config.model.name} was retired by its provider. Using {suggested[0]} instead; "
                                  "change it with /model.")
            config.model.name = suggested[0]


def load_config() -> Config:
    """Load and check tukicode.toml; without a file, use the defaults."""
    global _config_instance
    if _config_instance is not None:
        return _config_instance

    config_path = get_app_dir() / "tukicode.toml"
    example_path = get_app_dir() / "tukicode.toml.example"
    if not config_path.exists():
        if not example_path.exists():
            _config_instance = Config()
            return _config_instance
        shutil.copy(example_path, config_path)

    try:
        data = tomllib.loads(config_path.read_text(encoding="utf-8-sig"))
        config = _read_section(Config, data, "")
        for name, allowed in (("risk_level", ("none", "low", "medium", "high")), ("autonomy_level", ("low", "medium", "high"))):
            value = getattr(config.agent, name).lower()
            if value not in allowed:
                raise ConfigError(f"agent.{name} must be one of: {', '.join(allowed)}.")
            setattr(config.agent, name, value)
        if config.model.context_window < 2048 or config.model.max_tokens < 1:
            raise ConfigError("model.context_window must be at least 2048 and model.max_tokens at least 1.")
    except (ConfigError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ConfigError(f"{config_path}: {error}\nFix the file, or run 'tuki config --setup' to create a new one "
                          "(the current file is kept as a copy).") from None
    _replace_retired_models(config)
    _config_instance = config
    return config


def reset_config() -> Path:
    """Set an unusable file aside and continue with the defaults. Returns the copy."""
    global _config_instance
    path = get_app_dir() / "tukicode.toml"
    number = 1
    while (copy := path.with_name(f"tukicode.toml.broken-{number}")).exists():
        number += 1
    os.replace(path, copy)
    _config_instance = Config()
    return copy

def _dump_toml(data: dict) -> str:
    """Serialize configuration values with TOML-compatible string escaping."""
    lines = []
    def write_table(values, path=()):
        if path:
            lines.append("[" + ".".join(path) + "]")
        for key, value in values.items():
            if not isinstance(value, dict):
                encoded = json.dumps(value, ensure_ascii=False, allow_nan=False).replace("\x7f", "\\u007f")
                lines.append(f"{key} = {encoded}")
        lines.append("")
        for key, value in values.items():
            if isinstance(value, dict):
                write_table(value, path + (key,))
    write_table(data)
    text = "\n".join(lines)
    tomllib.loads(text)  # Never replace a working config with invalid TOML.
    return text


def save_config(config: Config):
    """Atomically save all providers, escaping paths, quotes and control characters."""
    config_path = get_app_dir() / "tukicode.toml"
    data = asdict(config)
    for (section, name), (temporary, saved) in config._temporary.items():
        if data[section][name] == temporary:
            data[section][name] = saved
    text = _dump_toml(data)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=config_path.parent,
                                         prefix=".tukicode-", suffix=".tmp", delete=False) as output:
            temporary_path = Path(output.name)
            output.write(text)
        os.replace(temporary_path, config_path)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()
