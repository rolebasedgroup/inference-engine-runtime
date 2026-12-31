"""Config-file half of configuration — the env var's quieter sibling.

Discovery follows the ruff/uv convention: ``IK_CONFIG_FILE`` pins an explicit
path; otherwise ``inferencekit.toml`` / ``.inferencekit.toml`` / a
``pyproject.toml`` carrying ``[tool.inferencekit]`` is searched from the
working directory upward, first hit wins. Precedence is the community
consensus (Docker Compose, systemd, pydantic-settings): an explicit
environment variable always beats the file.

The file maps onto the very same ``IK_*`` variables the env path uses, so
features never learn that a file was involved: mapping is declared per
feature via ``registry.register(params={...})`` rather than derived from
names.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field

from inference_kit import registry

try:
    import tomllib as _toml
except ImportError:  # Python < 3.11 — optional dependency, not a hard one
    try:
        import tomli as _toml
    except ImportError:
        _toml = None

#: Discovery input, not a merged config key: explicit path to the config
#: file. Doubles as the channel the launcher uses to pin the resolved file
#: for the engine's in-process half — it stamps the absolute path into the
#: exec'd environment next to ``IK_WRAPPED``.
CONFIG_FILE_VAR = "IK_CONFIG_FILE"

#: Framework-level keys the file accepts (kebab-case) → the env var each
#: maps onto.
_FRAMEWORK_KEYS = {
    "level": "IK_ALL",
    "dry-run": "IK_DRY_RUN",
    "extension-dir": "IK_EXTENSION_DIR",
    "scenario": "IK_SCENARIO",
}

#: Standalone file names, in priority order (a directory's standalone file
#: beats its ``pyproject.toml``).
_STANDALONE_NAMES = ("inferencekit.toml", ".inferencekit.toml")


class ConfigFileError(Exception):
    """Hard config-file failure — the launcher refuses to start (exit 78)."""


@dataclass(frozen=True)
class FileConfig:
    """The parsed file: framework keys, feature sections, nothing else.

    ``path`` is ``None`` when no file was found or parsing was unavailable;
    both mean pure env mode.
    """

    path: str | None
    framework: Mapping[str, object] = field(default_factory=dict)
    features: Mapping[str, Mapping[str, object]] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()


def read(
    env: Mapping[str, str],
    *,
    start_dir: str | None = None,
    quiet: bool = False,
) -> FileConfig:
    """Discover, parse, and structurally validate the config file.

    Raises :class:`ConfigFileError` on hard failures unless ``quiet`` — the
    in-process half passes ``quiet=True`` (an engine process must degrade to
    pure env, never die), the launcher does not.
    """
    path = _discover(env, start_dir)
    if path is None:
        return FileConfig(None)
    if not os.path.isfile(path):  # only reachable via an explicit IK_CONFIG_FILE
        if quiet:
            return FileConfig(None)
        raise ConfigFileError(f"{CONFIG_FILE_VAR}={path!r}: file not found")
    if _toml is None:
        if not quiet:
            sys.stderr.write(
                f"[inferencekit] found config file {path} but no TOML parser "
                f"is available (Python < 3.11 without tomli); ignoring it — "
                f"pip install inference-kit[toml] to enable\n"
            )
        return FileConfig(None)
    try:
        with open(path, "rb") as fh:
            data = _toml.load(fh)
    except _toml.TOMLDecodeError as exc:
        if quiet:
            return FileConfig(None)
        raise ConfigFileError(f"{path}: invalid TOML: {exc}") from exc
    except OSError as exc:
        if quiet:
            return FileConfig(None)
        raise ConfigFileError(f"{path}: cannot read config file: {exc}") from exc
    if os.path.basename(path) == "pyproject.toml":
        tool = data.get("tool")
        table = tool.get("inferencekit") if isinstance(tool, dict) else None
        if not isinstance(table, dict):
            if quiet:
                return FileConfig(None)
            raise ConfigFileError(
                f"{path}: explicit IK_CONFIG_FILE pyproject.toml without a "
                f"[tool.inferencekit] section"
            )
    else:
        table = data
    framework, features, warnings = _split(table, path)
    return FileConfig(path, framework, features, tuple(warnings))


def _discover(env: Mapping[str, str], start_dir: str | None) -> str | None:
    """``IK_CONFIG_FILE`` if set; else the first candidate walking upward."""
    explicit = env.get(CONFIG_FILE_VAR, "").strip()
    if explicit:
        return os.path.abspath(os.path.expanduser(explicit))
    directory = os.path.abspath(start_dir or os.getcwd())
    while True:
        for name in _STANDALONE_NAMES:
            candidate = os.path.join(directory, name)
            if os.path.isfile(candidate):
                return candidate
        pyproject = os.path.join(directory, "pyproject.toml")
        if os.path.isfile(pyproject) and _carries_section(pyproject):
            return pyproject
        parent = os.path.dirname(directory)
        if parent == directory:
            return None
        directory = parent


def _carries_section(path: str) -> bool:
    """Whether a pyproject.toml on the walk-up path is ours to read.

    A pyproject we cannot parse carries no section by construction, so the
    walk continues past it.
    """
    if _toml is None:
        return False
    try:
        with open(path, "rb") as fh:
            data = _toml.load(fh)
    except (OSError, _toml.TOMLDecodeError):
        return False
    tool = data.get("tool")
    return isinstance(tool, dict) and isinstance(tool.get("inferencekit"), dict)


def _split(
    table: Mapping[str, object], path: str
) -> tuple[dict[str, object], dict[str, dict[str, object]], list[str]]:
    """Separate framework keys from the features table; validate structure.

    Value semantics are *not* checked here — once stringified, file values
    get exactly the parsing (and leniency) of hand-written env values.
    """
    framework: dict[str, object] = {}
    features: dict[str, dict[str, object]] = {}
    warnings: list[str] = []
    for key, value in table.items():
        if key == "features":
            if not isinstance(value, dict) or not all(isinstance(v, dict) for v in value.values()):
                raise ConfigFileError(f"{path}: [features] must be a table of feature tables")
            features = value
        elif key in _FRAMEWORK_KEYS:
            _check_framework(path, key, value)
            framework[key] = value
        else:
            warnings.append(f"{path}: unknown key {key!r} — ignored")
    for name, section in features.items():
        for fkey, fvalue in section.items():
            if fkey == "enabled" and not isinstance(fvalue, bool):
                raise ConfigFileError(f"{path}: features.{name}.enabled must be a boolean")
            if not isinstance(fvalue, (str, int, bool)):
                raise ConfigFileError(
                    f"{path}: features.{name}.{fkey}: value must be str, int, or bool"
                )
    return framework, features, warnings


def _check_framework(path: str, key: str, value: object) -> None:
    if key == "level":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigFileError(f"{path}: level must be an integer, got {value!r}")
    elif key == "dry-run":
        if not isinstance(value, bool):
            raise ConfigFileError(f"{path}: dry-run must be a boolean, got {value!r}")
    elif key == "scenario":
        # A scenario name is a value, not a 0/1 switch: blank means the
        # user meant nothing, so it is refused rather than silently mapped.
        if not isinstance(value, str) or not value.strip():
            raise ConfigFileError(f"{path}: scenario must be a non-empty string, got {value!r}")
    else:  # extension-dir
        ok = isinstance(value, str) or (
            isinstance(value, list) and all(isinstance(x, str) for x in value)
        )
        if not ok:
            raise ConfigFileError(
                f"{path}: extension-dir must be a string or list of strings, got {value!r}"
            )


def framework_values(config: FileConfig) -> dict[str, str]:
    """The file's framework keys, as the ``IK_*`` variables they configure."""
    out: dict[str, str] = {}
    for key, value in config.framework.items():
        if key == "dry-run":
            out[_FRAMEWORK_KEYS[key]] = "1" if value else "0"
        elif key == "extension-dir":
            dirs = value if isinstance(value, list) else [value]
            out[_FRAMEWORK_KEYS[key]] = os.pathsep.join(dirs)
        else:
            out[_FRAMEWORK_KEYS[key]] = str(value)
    return out


def feature_values(config: FileConfig) -> tuple[dict[str, str], tuple[str, ...]]:
    """Map ``[features.<name>]`` sections onto ``IK_*`` vars via ``params``.

    Mapping is declared, never derived: ``size-bytes → IK_PYTHON_PIPE_SIZE_BYTES`` is irregular on
    purpose, so each feature names its own keys. Unknown features and
    unknown keys warn (ruff's behavior) rather than fail the launch.
    """
    out: dict[str, str] = {}
    warnings: list[str] = []
    known = {f.name: f for f in registry.registered()}
    for name, section in config.features.items():
        feature = known.get(name)
        if feature is None:
            warnings.append(f"{config.path}: unknown feature {name!r} — section ignored")
            continue
        for key, value in section.items():
            if key == "enabled":
                out[feature.switch] = "1" if value else "0"
                continue
            var = feature.params.get(key)
            if var is None:
                warnings.append(f"{config.path}: {name}: unknown key {key!r} — ignored")
                continue
            out[var] = _stringify(value)
    return out, tuple(warnings)


def _stringify(value: object) -> str:
    """Booleans keep the IK switch semantics; everything else is str()."""
    if value is True:
        return "1"
    if value is False:
        return "0"
    return str(value)


#: Process-lifetime cache — the engine calls its plugin entry point more
#: than once per process, and re-reading would re-warn every time.
_merged_cache: dict[str, str] | None = None


def _reset() -> None:
    """Test seam only: forget the merged cache (see tests/test_config_file.py)."""
    global _merged_cache
    _merged_cache = None


def merged(env: Mapping[str, str], *, quiet: bool = False) -> dict[str, str]:
    """One-shot for the in-process entries: read, map, merge over ``env``.

    Callers pass ``quiet=registry.is_wrapped(env)``: the launcher's Summary
    already spoke, and a scheduler × N process tree must not repeat lines.
    A hard file failure degrades to pure ``env`` even when loud — the engine
    must never die because of us (the *launcher* is the one that refuses).

    The result is cached for the process lifetime; ``env`` is consulted only
    on the first call, so every caller must pass the live ``os.environ``
    (they all do — this runs from engine entry points, not library code).
    """
    global _merged_cache
    if _merged_cache is not None:
        return dict(_merged_cache)
    try:
        config = read(env, quiet=quiet)
        feature_env, warnings = feature_values(config)
        file_env = framework_values(config)
        file_env.update(feature_env)
    except ConfigFileError as exc:
        if quiet:
            _merged_cache = dict(env)
            return dict(_merged_cache)
        sys.stderr.write(f"[inferencekit] ignoring config file: {exc}\n")
        _merged_cache = dict(env)
        return dict(_merged_cache)
    if not quiet:
        for warning in (*config.warnings, *warnings):
            sys.stderr.write(f"[inferencekit] config: {warning}\n")
    result = {**file_env, **env}
    _merged_cache = result
    return dict(result)
