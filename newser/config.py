# version: 0.1.0
"""Loads and validates config.yaml, topics.toml and channels/*.yaml (newser.md)."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

import yaml

DEFAULT_CONFIG = Path("~/.config/newser/config.yaml")
MEDIA_KINDS = ("photo", "video", "file", "audio", "voice", "video_note", "gif", "sticker")
RULE_NAMES = ("drop", "bypass", "edit_rules", "recheck_rules", "summarize_rules")
MODEL_KEYS = ("filter_basic", "filter_smart", "edits", "sorter", "factcheck", "summarize")
OTHER_TOPIC = "other"  # built in; not a key of topics.toml

# Used when config.yaml omits `default_rules` or one of its lists. `[]` means no rules.
BUILTIN_RULES: Mapping[str, tuple[str, ...]] = {
    "drop": (
        "Advertisements: paid or promotional content for a product, service, channel or event. "
        "A news report about a company is not an advertisement.",
    ),
    "bypass": (),
    "edit_rules": (
        "Post edits that change facts, numbers, names, claims or meaning, or add or remove "
        "information, including appended updates.",
        "Post edits that add, remove or replace media.",
        "Ignore corrections of spelling, grammar, punctuation, formatting or emoji, and rewording "
        "with the same meaning.",
    ),
    "recheck_rules": (
        "Check the facts again if the edit adds or changes a factual claim, such as a number, "
        "name, date, place or event.",
    ),
    "summarize_rules": (
        "Write in the language of the input.",
        "State the main facts first.",
    ),
}


class ConfigError(Exception):
    """A config file cannot be used. The message names the file and the key."""


@dataclass(frozen=True)
class Telegram:
    api_id: int
    api_hash: str = field(repr=False)
    delivery_chat: int


@dataclass(frozen=True)
class Llm:
    base_url: str
    api_key: str = field(repr=False)
    models: Mapping[str, str]


@dataclass(frozen=True)
class FactCheck:
    searxng_url: str
    browserless_url: str
    browserless_token: str = field(repr=False)
    max_tool_calls: int


@dataclass(frozen=True)
class SourceCfg:
    """Settings of one source, as returned by app.source_cfg(chat_id).

    The rule lists are the channel file's own lists (empty if not set). Use rules.select
    to get the rules in force.
    """

    source: str | None  # None: the chat has no active channel file
    interval: timedelta
    fact_check: bool
    report_unverified: bool
    summarize: bool
    no_media: bool
    media_bypass: tuple[str, ...]
    recheck_window: timedelta
    drop: tuple[str, ...] = ()
    bypass: tuple[str, ...] = ()
    edit_rules: tuple[str, ...] = ()
    recheck_rules: tuple[str, ...] = ()
    summarize_rules: tuple[str, ...] = ()


@dataclass(frozen=True)
class Channel:
    """One valid channels/*.yaml file. `settings` and `rules` hold only the keys it sets."""

    path: Path
    source: str
    settings: Mapping[str, object]
    rules: Mapping[str, tuple[str, ...]]


@dataclass(frozen=True)
class Config:
    path: Path
    channels_dir: Path
    topics_file: Path
    data_dir: Path
    telegram: Telegram
    llm: Llm
    factcheck: FactCheck
    defaults: Mapping[str, object]  # every setting
    group_defaults: Mapping[str, object]  # only what group chats override
    default_rules: Mapping[str, tuple[str, ...]]  # every rule list
    deliver_interval: timedelta
    read_check_interval: timedelta
    merge_window: timedelta
    merge_candidates: int
    media_group_gap: timedelta
    summary_max_words: int
    max_media_mb: int

    def source_cfg(self, channel: Channel | None, is_group: bool) -> SourceCfg:
        values = dict(self.defaults)
        if is_group:
            values.update(self.group_defaults)
        if channel is not None:
            values.update(channel.settings)
            values.update(channel.rules)
        return SourceCfg(source=channel.source if channel else None, **values)


# --- value converters: return the converted value or raise ValueError ---------------------------


def _text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("expected a non-empty string")
    return value


def _optional_text(value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("expected a string")
    return value


def _flag(value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError("expected true or false")
    return value


def _integer(minimum: int | None = None, maximum: int | None = None) -> Callable[[object], int]:
    def convert(value: object) -> int:
        if type(value) is not int:
            raise ValueError("expected an integer")
        if minimum is not None and value < minimum:
            raise ValueError(f"must be at least {minimum}")
        if maximum is not None and value > maximum:
            raise ValueError(f"must be at most {maximum}")
        return value

    return convert


_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}


def _duration(value: object) -> timedelta:
    match = re.fullmatch(r"([0-9]+)([smhd])", value) if isinstance(value, str) else None
    if match is None:
        raise ValueError('expected an integer followed by s, m, h or d, such as "10m"')
    try:
        return timedelta(**{_UNITS[match[2]]: int(match[1])})
    except OverflowError:
        raise ValueError("duration is too long") from None


def _period(value: object) -> timedelta:
    duration = _duration(value)
    if not duration:
        raise ValueError("must be longer than 0")
    return duration


def _media_kinds(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ValueError("expected a list of media kinds")
    unknown = [str(kind) for kind in value if kind not in MEDIA_KINDS]
    if unknown:
        raise ValueError(f"unknown media kind(s): {', '.join(unknown)}")
    return tuple(value)


def _rule_list(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(r, str) and r.strip() for r in value):
        raise ValueError("expected a list of non-empty strings")
    return tuple(value)


_USERNAME = r"[A-Za-z][A-Za-z0-9_]{2,31}"


def _source(value: object) -> str:
    if type(value) is int:
        return str(value)
    if isinstance(value, str):
        value = value.strip()
        if re.fullmatch(rf"@{_USERNAME}|https://t\.me/{_USERNAME}/?|-?[0-9]+", value):
            return value
    raise ValueError("expected @username, https://t.me/<name> or a numeric chat id")


# --- schemas: key -> (converter, default) -------------------------------------------------------

_REQUIRED = object()

_SETTINGS = {
    "interval": (_period, timedelta(minutes=10)),
    "fact_check": (_flag, True),
    "report_unverified": (_flag, False),
    "summarize": (_flag, False),
    "no_media": (_flag, False),
    "media_bypass": (_media_kinds, MEDIA_KINDS),
    "recheck_window": (_duration, timedelta(hours=48)),
}
_RULES = {name: (_rule_list, BUILTIN_RULES[name]) for name in RULE_NAMES}
_TELEGRAM = {
    "api_id": (_integer(1), _REQUIRED),
    "api_hash": (_text, _REQUIRED),
    "delivery_chat": (_integer(maximum=-1), _REQUIRED),
}
_LLM = {
    "base_url": (_text, _REQUIRED),
    "api_key": (_text, _REQUIRED),
    "models": (lambda value: value, _REQUIRED),
}
_MODELS = {key: (_text, _REQUIRED) for key in MODEL_KEYS}
_FACTCHECK = {
    "searxng_url": (_text, "http://localhost:8080"),
    "browserless_url": (_text, "http://localhost:3000"),
    "browserless_token": (_optional_text, ""),
    "max_tool_calls": (_integer(0), 6),
}
_SECTIONS = ("telegram", "llm", "factcheck", "defaults", "group_defaults", "default_rules")
_TOP = {
    "channels_dir": (_text, "channels"),
    "topics_file": (_text, "topics.toml"),
    "data_dir": (_text, "~/.local/share/newser"),
    "deliver_interval": (_period, timedelta(minutes=10)),
    "read_check_interval": (_period, timedelta(minutes=1)),
    "merge_window": (_duration, timedelta(hours=48)),
    "merge_candidates": (_integer(0), 60),
    "media_group_gap": (_duration, timedelta(minutes=2)),
    "summary_max_words": (_integer(1), 150),
    "max_media_mb": (_integer(1), 2000),
}


def _mapping(where: str, data: object, allowed) -> dict:
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{where.rstrip('.: ')}: expected a mapping")
    unknown = sorted(str(key) for key in data if key not in allowed)
    if unknown:
        raise ConfigError(f"{where.rstrip('.: ')}: unknown key(s): {', '.join(unknown)}")
    return data


def _read(where: str, data: object, schema: Mapping, *, present_only: bool = False) -> dict:
    """Convert the keys of `data`. Missing keys get their default unless present_only."""
    data = _mapping(where, data, schema)
    result = {}
    for key, (convert, default) in schema.items():
        if key in data:
            try:
                result[key] = convert(data[key])
            except ValueError as error:
                raise ConfigError(f"{where}{key}: {error}") from None
        elif present_only:
            continue
        elif default is _REQUIRED:
            raise ConfigError(f"{where}{key}: missing")
        else:
            result[key] = default
    return result


def _load_yaml(path: Path) -> object:
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise ConfigError(f"{path}: {error.strerror}") from None
    except yaml.MarkedYAMLError as error:
        # str(error) quotes the offending line, which can contain a secret.
        mark = error.problem_mark or error.context_mark
        line = f"line {mark.line + 1}: " if mark else ""
        raise ConfigError(f"{path}: {line}{error.problem or 'invalid YAML'}") from None
    except (yaml.YAMLError, ValueError):
        raise ConfigError(f"{path}: invalid YAML or not UTF-8") from None


def load(path: Path | str) -> Config:
    """Load config.yaml. Relative paths are relative to its directory."""
    path = Path(path).expanduser().absolute()
    where = f"{path}: "
    data = _mapping(where, _load_yaml(path), (*_TOP, *_SECTIONS))
    top = _read(where, {key: value for key, value in data.items() if key in _TOP}, _TOP)

    def directory(value: str) -> Path:
        expanded = Path(value).expanduser()
        return expanded if expanded.is_absolute() else path.parent / expanded

    for key in ("channels_dir", "topics_file", "data_dir"):
        top[key] = directory(top[key])

    llm = _read(f"{where}llm.", data.get("llm"), _LLM)
    llm["models"] = _read(f"{where}llm.models.", llm["models"], _MODELS)
    telegram = _mapping(f"{where}telegram.", data.get("telegram"), (*_TELEGRAM, "bot_token"))
    # Accept old files without retaining, validating or logging the obsolete credential.
    telegram = {key: value for key, value in telegram.items() if key != "bot_token"}
    group_defaults = data.get("group_defaults", {"no_media": True})
    return Config(
        path=path,
        telegram=Telegram(**_read(f"{where}telegram.", telegram, _TELEGRAM)),
        llm=Llm(**llm),
        factcheck=FactCheck(**_read(f"{where}factcheck.", data.get("factcheck"), _FACTCHECK)),
        defaults=_read(f"{where}defaults.", data.get("defaults"), _SETTINGS),
        group_defaults=_read(
            f"{where}group_defaults.", group_defaults, _SETTINGS, present_only=True
        ),
        default_rules=_read(f"{where}default_rules.", data.get("default_rules"), _RULES),
        **top,
    )


def load_channel(path: Path) -> Channel:
    """Load one channels/*.yaml file."""
    schema = {"source": (_source, _REQUIRED), **_SETTINGS, **_RULES}
    values = _read(f"{path}: ", _load_yaml(path), schema, present_only=True)
    if "source" not in values:
        raise ConfigError(f"{path}: source: missing")
    return Channel(
        path=path,
        source=values["source"],
        settings={key: values[key] for key in _SETTINGS if key in values},
        rules={key: values[key] for key in RULE_NAMES if key in values},
    )


def channel_files(directory: Path) -> list[Path]:
    """The channel files in name order. Hidden files (editor temporaries) are not channel files."""
    return sorted(p for p in directory.glob("*.yaml") if p.is_file() and not p.name.startswith("."))


def source_key(source: str) -> str:
    """Equal for two spellings of one source. A username and a numeric id are not matched here."""
    if source.lstrip("-").isdigit():
        return str(int(source))
    return "@" + source.rstrip("/").rsplit("/", 1)[-1].lstrip("@").lower()


def load_topics(path: Path) -> dict[str, list[str]]:
    """Load topics.toml: {topic: rules}."""
    try:
        with path.open("rb") as file:
            data = tomllib.load(file)
    except OSError as error:
        raise ConfigError(f"{path}: {error.strerror}") from None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        raise ConfigError(f"{path}: {error}") from None
    for key, rules in data.items():
        if not re.fullmatch(r"\w+", key):
            raise ConfigError(f"{path}: {key!r}: only letters, digits and _ are allowed")
        if not (isinstance(rules, list) and rules and all(isinstance(r, str) and r.strip() for r in rules)):
            raise ConfigError(f"{path}: {key}: expected a non-empty array of strings")
    return data


def check(path: Path | str) -> list[str]:
    """Validate all config files without contacting anything. Returns the errors."""
    try:
        cfg = load(path)
    except ConfigError as error:
        return [str(error)]
    errors = []
    try:
        load_topics(cfg.topics_file)
    except ConfigError as error:
        errors.append(str(error))
    if not cfg.channels_dir.is_dir():
        errors.append(f"{cfg.channels_dir}: not a directory")
    seen: dict[str, str] = {}
    for file in channel_files(cfg.channels_dir):
        try:
            channel = load_channel(file)
        except ConfigError as error:
            errors.append(str(error))
            continue
        key = source_key(channel.source)
        if key == str(cfg.telegram.delivery_chat):
            errors.append(f"{file}: source: delivery_chat cannot be a source")
        elif key in seen:
            errors.append(f"{file}: source: same source as {seen[key]}")
        else:
            seen[key] = file.name
    return errors


def permission_warning(path: Path) -> str | None:
    """A warning if the file with the secrets is readable by other users."""
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        return None
    if mode & 0o077:
        return f"warning: {path} has mode {mode:o}; it holds secrets and should have mode 600"
    return None
