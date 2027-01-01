# version: 0.1.0
import os
from datetime import timedelta

import pytest

from fakes import DELIVERY_CHAT, add_channel, write_config
from newser import config
from newser.__main__ import main

# The config.yaml block of newser.md.
SPEC_CONFIG = """
channels_dir: channels
topics_file: topics.toml
data_dir: ~/.local/share/newser

telegram:
  api_id: 12345                   # from my.telegram.org
  api_hash: "replace"
  delivery_chat: -1001234567890

llm:
  base_url: http://localhost:4000/v1
  api_key: "replace"
  models:
    filter_basic: example-fast-model
    filter_smart: example-general-model
    edits: example-general-model
    sorter: example-general-model
    factcheck: example-reasoning-model
    summarize: example-reasoning-model

factcheck:
  searxng_url: http://localhost:8080
  browserless_url: http://localhost:3000
  browserless_token: ""
  max_tool_calls: 6

defaults:                         # a channel file may override each
  interval: 10m
  fact_check: true
  report_unverified: false
  summarize: false
  no_media: false
  media_bypass: [photo, video, file, audio, voice, video_note, gif, sticker]
  recheck_window: 48h

group_defaults:                   # group chats only; applied over defaults
  no_media: true

default_rules:                    # a channel's list of the same name replaces one of these
  drop:
    - "Advertisements: paid or promotional content for a product, service, channel or event. A news report about a company is not an advertisement."
  bypass: []
  edit_rules:
    - "Post edits that change facts, numbers, names, claims or meaning, or add or remove information, including appended updates."
    - "Post edits that add, remove or replace media."
    - "Ignore corrections of spelling, grammar, punctuation, formatting or emoji, and rewording with the same meaning."
  recheck_rules:
    - "Check the facts again if the edit adds or changes a factual claim, such as a number, name, date, place or event."
  summarize_rules:
    - "Write in the language of the input."
    - "State the main facts first."

deliver_interval: 10m
read_check_interval: 1m
merge_window: 48h
merge_candidates: 60
media_group_gap: 2m
summary_max_words: 150
max_media_mb: 2000                # larger files are linked, not copied
"""


def test_spec_example_equals_the_built_in_defaults(tmp_path):
    (tmp_path / "config.yaml").write_text(SPEC_CONFIG)
    spec = config.load(tmp_path / "config.yaml")
    minimal = config.load(write_config(tmp_path / "minimal"))
    assert spec.telegram.delivery_chat == -1001234567890
    assert spec.channels_dir == tmp_path / "channels"
    for name in (
        "factcheck", "defaults", "group_defaults", "default_rules", "deliver_interval",
        "read_check_interval", "merge_window", "merge_candidates", "media_group_gap",
        "summary_max_words", "max_media_mb",
    ):
        assert getattr(spec, name) == getattr(minimal, name), name
    for secret in ("api_hash", "api_key"):
        assert secret not in repr(spec)  # secrets stay out of logs


@pytest.mark.parametrize("settings, message", [
    ({"deliver_intervall": "1m"}, "unknown key"),
    ({"deliver_interval": "10"}, "deliver_interval"),
    ({"deliver_interval": "0s"}, "longer than 0"),
    ({"defaults": {"media_bypass": ["image"]}}, "unknown media kind"),
    ({"default_rules": {"drop": "ads"}}, "list of non-empty strings"),
    ({"factcheck": {"max_tool_calls": -1}}, "at least 0"),
    ({"telegram": {"api_id": 1}}, "telegram.api_hash: missing"),
])
def test_invalid_config(tmp_path, settings, message):
    with pytest.raises(config.ConfigError, match=message):
        config.load(write_config(tmp_path, **settings))


def test_yaml_error_does_not_quote_the_file(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("telegram:\n  api_hash: SECRET: x\n")
    with pytest.raises(config.ConfigError, match="line 2") as error:
        config.load(path)
    assert "SECRET" not in str(error.value)


def test_obsolete_bot_token_is_discarded(tmp_path):
    path = write_config(tmp_path)
    current = config.load(path)
    path.write_text(path.read_text().replace("telegram:\n", "telegram:\n  bot_token: obsolete\n"))
    assert config.load(path) == current
    assert not hasattr(current.telegram, "bot_token")
    assert config.check(path) == []


def test_channel_file(tmp_path):
    path = tmp_path / "a.yaml"
    path.write_text('source: "@Example"\ninterval: 5m\nbypass: ["Raffle"]\ndrop:\n')
    channel = config.load_channel(path)
    assert channel.source == "@Example"
    assert channel.settings == {"interval": timedelta(minutes=5)}
    assert channel.rules == {"bypass": ("Raffle",), "drop": ()}


@pytest.mark.parametrize("text, message", [
    ("interval: 5m\n", "source: missing"),
    ("source: '@abc'\nintervall: 5m\n", "unknown key"),
    ("source: '@abc'\nmedia_bypass: [image]\n", "unknown media kind"),
    ("source: abc\n", "expected @username"),
    ("source: '@abc'\nfact_check: 1\n", "true or false"),
])
def test_invalid_channel_file(tmp_path, text, message):
    path = tmp_path / "a.yaml"
    path.write_text(text)
    with pytest.raises(config.ConfigError, match=message):
        config.load_channel(path)


def test_source_cfg(app):
    group, other = -1001000000001, -1001000000002
    add_channel(app, group, is_group=True, interval="1m")
    add_channel(app, other)
    assert app.source_cfg(group).no_media  # from group_defaults
    assert app.source_cfg(group).interval == timedelta(minutes=1)
    assert not app.source_cfg(other).no_media
    del app.channels[group]  # the file was removed
    removed = app.source_cfg(group)
    assert (removed.source, removed.interval, removed.no_media) == (None, timedelta(minutes=10), True)


def test_topics(tmp_path):
    path = tmp_path / "topics.toml"
    path.write_text('tech = ["AI"]\n"политика" = ["Elections"]\n', encoding="utf-8")
    assert list(config.load_topics(path)) == ["tech", "политика"]
    for text in ('"two words" = ["x"]', "tech = []", 'tech = "x"'):
        path.write_text(text)
        with pytest.raises(config.ConfigError):
            config.load_topics(path)


def test_check_command(tmp_path, capsys):
    previous = os.umask(0)
    os.umask(previous)
    try:
        path = write_config(tmp_path)
        channels = tmp_path / "channels"
        (channels / "a.yaml").write_text('source: "@news"\n')
        assert main(["check", "--config", str(path)]) == 0
        assert main(["--config", str(path), "check"]) == 0
        (channels / "b.yaml").write_text('source: "https://t.me/News"\n')
        (channels / "c.yaml").write_text(f"source: {DELIVERY_CHAT}\n")
        (tmp_path / "topics.toml").write_text('"bad topic" = ["x"]\n')
        capsys.readouterr()
        assert main(["check", "--config", str(path)]) == 1
        errors = capsys.readouterr().err.splitlines()
        assert len(errors) == 3
        assert "topics.toml" in errors[0]
        assert "same source as a.yaml" in errors[1]
        assert "delivery_chat" in errors[2]
    finally:
        os.umask(previous)
