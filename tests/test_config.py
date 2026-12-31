from dataclasses import asdict
import tomllib

import pytest
import config


def test_all_providers_and_special_characters_round_trip(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "get_app_dir", lambda: tmp_path)
    monkeypatch.setattr(config, "_config_instance", None)
    settings = config.Config()
    settings.model.provider = "gemini"
    settings.openrouter.models = [r'C:\projects\folder', 'single\' and "double"', 'Español 🐸', '\x7f']
    settings.openrouter.api_key = 'fake\\key"with\nnewlines\tand tabs'
    settings.openrouter.model = "custom-router-model"
    settings.gemini.api_key = "fake-gemini-key"
    settings.gemini.model = "custom-gemini"
    settings.anthropic.api_key = "fake-anthropic-key"
    settings.anthropic.model = "custom-anthropic"
    config.save_config(settings)
    with (tmp_path / "tukicode.toml").open("rb") as stream:
        tomllib.load(stream)
    restored = config.load_config()
    assert asdict(restored) == asdict(settings)


def test_failed_atomic_replace_preserves_existing_config(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "get_app_dir", lambda: tmp_path)
    target = tmp_path / "tukicode.toml"
    target.write_text('existing = "keep me"\n', encoding="utf-8")
    def fail_replace(*args):
        raise OSError("simulated disk failure")
    monkeypatch.setattr(config.os, "replace", fail_replace)
    with pytest.raises(OSError):
        config.save_config(config.Config())
    assert target.read_text(encoding="utf-8") == 'existing = "keep me"\n'
    assert not list(tmp_path.glob(".tukicode-*.tmp"))


def test_setup_rejects_shell_command_without_displaying_stored_key(tmp_path, monkeypatch):
    from typer.testing import CliRunner
    from tuki import app
    settings = config.Config()
    settings.openrouter.api_key = "fake-existing-secret-1234"
    monkeypatch.setattr(config, "_config_instance", settings)
    monkeypatch.setattr(config, "get_app_dir", lambda: tmp_path)
    result = CliRunner().invoke(app, ["config", "--setup"], input="2\n.\\.venv\\Scripts\\python.exe .\\tuki.py config --setup\n")
    assert result.exit_code == 1
    assert "not a terminal command" in result.output
    assert settings.openrouter.api_key not in result.output
    assert not (tmp_path / "tukicode.toml").exists()


def test_installed_config_uses_writable_user_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "__file__", str(tmp_path / "site-packages" / "config.py"))
    monkeypatch.setattr(config.sys, "frozen", False, raising=False)
    monkeypatch.setattr(config.sys, "platform", "win32")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local-appdata"))
    assert config.get_app_dir() == tmp_path / "local-appdata" / "TukiCode"


def test_existing_source_config_is_preserved(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "__file__", str(tmp_path / "config.py"))
    monkeypatch.setattr(config.sys, "frozen", False, raising=False)
    (tmp_path / "tukicode.toml").write_text("setup_completed = true\n")
    assert config.get_app_dir() == tmp_path


@pytest.fixture
def app_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "get_app_dir", lambda: tmp_path)
    monkeypatch.setattr(config, "_config_instance", None)
    return tmp_path


@pytest.mark.parametrize("text,expected", [
    ("[model\nname=1", "Expected"), ('[model]\nmax_tokens = "many"', "whole number"),
    ('[agent]\nrisk_level = "extreme"', "risk_level"), ('model = "x"', "section"),
    ("[history]\nsave_conversations = 1", "true or false"),
])
def test_unusable_file_is_explained(app_dir, text, expected):
    (app_dir / "tukicode.toml").write_text(text, encoding="utf-8")
    with pytest.raises(config.ConfigError, match=expected):
        config.load_config()


def test_file_with_bom_and_unknown_options_is_accepted(app_dir):
    text = '[model]\nname = "ñ"\n[agent]\nlanguage = "es"\n[search]\nmax_depth = 3\n'
    (app_dir / "tukicode.toml").write_text(text, encoding="utf-8-sig")
    assert config.load_config().model.name == "ñ"


def test_options_of_one_session_are_not_saved(app_dir):
    settings = config.load_config()
    settings.override("agent", "risk_level", "low")
    settings.change("agent", "autonomy_level", "medium")
    saved = tomllib.loads((app_dir / "tukicode.toml").read_text(encoding="utf-8"))
    assert saved["agent"]["risk_level"] == "high" and saved["agent"]["autonomy_level"] == "medium"
    settings.change("agent", "risk_level", "low")  # Now the user really wants it.
    assert tomllib.loads((app_dir / "tukicode.toml").read_text(encoding="utf-8"))["agent"]["risk_level"] == "low"


def test_only_retired_defaults_are_replaced(app_dir):
    (app_dir / "tukicode.toml").write_text(
        '[model]\nprovider = "gemini"\nname = "gemini-1.5-pro"\n[gemini]\nmodel = "gemini-1.5-pro"\n'
        '[anthropic]\nmodel = "my-own-model"\n', encoding="utf-8")
    settings = config.load_config()
    assert settings.model.name == settings.gemini.model == config.SUGGESTED_MODELS["gemini"][0]
    assert settings.anthropic.model == "my-own-model" and len(settings.notices) == 1


@pytest.mark.parametrize("value", ["", "relative"])
def test_settings_never_go_to_the_open_project(tmp_path, monkeypatch, value):
    monkeypatch.setattr(config, "__file__", str(tmp_path / "site-packages" / "config.py"))
    monkeypatch.setattr(config.sys, "frozen", False, raising=False)
    monkeypatch.setenv("LOCALAPPDATA", value)
    monkeypatch.setenv("XDG_CONFIG_HOME", value)
    assert config.get_app_dir().is_absolute()


def test_setup_recovers_from_a_broken_file(app_dir):
    from typer.testing import CliRunner
    from tuki import app
    (app_dir / "tukicode.toml").write_text("broken [", encoding="utf-8")
    CliRunner().invoke(app, ["config", "--setup"], input="9\n")
    assert (app_dir / "tukicode.toml.broken-1").read_text(encoding="utf-8") == "broken ["
