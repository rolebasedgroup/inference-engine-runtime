"""Keep noisy probe endpoints out of the engine's HTTP access log.

Both engines ship the filter themselves, so this feature only picks the
engine's own switch and never touches logging configuration:

* **SGLang** — ``--uvicorn-access-log-exclude-prefixes`` (since 0.5.8) feeds
  ``UvicornAccessLogFilter`` into uvicorn's ``LOGGING_CONFIG``. Matching is by
  **prefix** (query string stripped), so ``/health`` also silences
  ``/health_generate``.
* **vLLM** — ``--disable-access-log-for-endpoints`` (since 0.16.0) filters
  ``uvicorn.access`` records. Matching is by **exact** path (query string
  stripped), so ``/health`` does not silence ``/health_generate``. A logging
  config file (``--log-config-file``, defaulting to
  ``VLLM_LOGGING_CONFIG_PATH``) takes precedence over the flag in vLLM, so
  either one makes this feature skip.

The list comes from ``IK_ACCESS_LOG_FILTER_ENDPOINTS`` (comma-separated) and
has no default: level 1 is the lossless tier, and dropping access logs is an
observability change the user has to ask for.

Old or unidentifiable engines get a SkipFeature reason instead of an injected
flag — never pass an engine a flag it may not understand.
"""

from __future__ import annotations

from collections.abc import Sequence

from inference_kit.engines import SGLANG, VLLM, installed_version
from inference_kit.registry import Context, Injection, SkipFeature, register
from inference_kit.version import is_final_release, parse_version

NAME = "access_log_filter"

#: Config var for the endpoint list; the ``IK_ACCESS_LOG_FILTER`` switch stays
#: a pure 0/1 gate and never carries a value (``IK_<NAME>`` = switch,
#: ``IK_<NAME>_<PARAM>`` = value).
ENDPOINTS_VAR = "IK_ACCESS_LOG_FILTER_ENDPOINTS"

SGLANG_FLAG = "--uvicorn-access-log-exclude-prefixes"
SGLANG_SINCE = (0, 5, 8)

VLLM_FLAG = "--disable-access-log-for-endpoints"
VLLM_SINCE = (0, 16, 0)

#: vLLM's all-or-nothing switch. A user who turned access logs off entirely
#: has already decided; there is nothing left for this feature to filter.
VLLM_DISABLE_ALL_FLAG = "--disable-uvicorn-access-log"

#: vLLM resolves its uvicorn log config from this file first and only falls
#: back to ``--disable-access-log-for-endpoints``; the flag's default is
#: ``VLLM_LOGGING_CONFIG_PATH``, so either one shadows the injected flag.
VLLM_LOG_CONFIG_FLAG = "--log-config-file"
VLLM_LOG_CONFIG_ENV = "VLLM_LOGGING_CONFIG_PATH"

_GLOB_CHARS = ("*", "?")


def _release(since: tuple[int, ...]) -> str:
    return ".".join(str(part) for part in since)


def _parse_endpoints(raw: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The usable endpoints, and one warning per entry worth flagging."""
    endpoints: list[str] = []
    warnings: list[str] = []
    for entry in raw.split(","):
        path = entry.strip()
        if not path or path in endpoints:
            continue
        if not path.startswith("/"):
            warnings.append(f"dropped {path!r}: endpoint paths must start with '/'")
            continue
        if any(char in path for char in _GLOB_CHARS):
            warnings.append(
                f"{path!r} contains a glob character; neither engine expands "
                f"wildcards, so it matches literally"
            )
        endpoints.append(path)
    return tuple(endpoints), tuple(warnings)


def _requires_flag(version: str | None, flag: str, engine: str, since: tuple[int, ...]) -> None:
    """Skip unless ``version`` is a release that certainly carries ``flag``.

    The cycle that introduced the flag is trusted only once it is final: a
    prerelease or dev build of it may predate the merge, and an unknown
    argparse flag aborts engine startup — worse than a filtered log line.
    """
    parsed = parse_version(version)
    if parsed is None:
        raise SkipFeature(
            f"cannot determine the {engine} version; {flag} exists since "
            f"{_release(since)} — nothing injected rather than pass a flag the "
            f"engine may not understand"
        )
    if parsed < since:
        raise SkipFeature(
            f"{engine} {version} has no {flag} (added in {_release(since)}); "
            f"upgrade to filter access logs"
        )
    if parsed == since and not is_final_release(version):
        raise SkipFeature(
            f"{engine} {version} is a pre-release of the cycle that added {flag} "
            f"({_release(since)}); it may predate the change, so nothing is "
            f"injected rather than abort startup on an unknown flag"
        )


def _plan_sglang(
    ctx: Context,
    endpoints: Sequence[str],
    warnings: Sequence[str],
    version: str | None,
) -> Injection:
    if ctx.argv_has_flag(SGLANG_FLAG):
        raise SkipFeature(f"{SGLANG_FLAG} already set by user; not overriding it")

    _requires_flag(version, SGLANG_FLAG, SGLANG, SGLANG_SINCE)

    if "/" in endpoints:
        warnings = (
            *warnings,
            "'/' is a prefix of every path, so sglang suppresses every access log",
        )

    return Injection(
        # One token per path: sglang declares this flag with nargs="*", which
        # is safe here only because every endpoint starts with '/' and so can
        # never be read as the next flag.
        argv=(SGLANG_FLAG, *endpoints),
        note=(f"sglang {version}: access logs suppressed for {len(endpoints)} path prefix(es)"),
        warnings=warnings,
    )


def _plan_vllm(
    ctx: Context,
    endpoints: Sequence[str],
    warnings: Sequence[str],
    version: str | None,
) -> Injection:
    for flag in (VLLM_FLAG, VLLM_DISABLE_ALL_FLAG):
        if ctx.argv_has_flag(flag):
            raise SkipFeature(f"{flag} already set by user; not overriding it")

    if ctx.argv_has_flag(VLLM_LOG_CONFIG_FLAG) or ctx.env.get(VLLM_LOG_CONFIG_ENV):
        raise SkipFeature(
            f"a vLLM logging config file is set ({VLLM_LOG_CONFIG_FLAG} or "
            f"{VLLM_LOG_CONFIG_ENV}); vLLM builds its uvicorn log config from "
            f"that file and ignores {VLLM_FLAG}, so nothing is injected rather "
            f"than report a filter that never runs"
        )

    _requires_flag(version, VLLM_FLAG, VLLM, VLLM_SINCE)

    return Injection(
        # One comma-separated string, not one token per path: vLLM declares
        # this flag as a single str, and a second token would be read as a
        # positional argument.
        argv=(VLLM_FLAG, ",".join(endpoints)),
        note=(f"vllm {version}: access logs suppressed for {len(endpoints)} exact path(s)"),
        warnings=warnings,
    )


def plan(ctx: Context) -> Injection:
    raw = ctx.env.get(ENDPOINTS_VAR)
    endpoints, warnings = _parse_endpoints(raw) if raw is not None else ((), ())

    if not endpoints:
        if warnings:
            raise SkipFeature(
                f"{ENDPOINTS_VAR} has no usable endpoint path "
                f"({'; '.join(warnings)}); nothing injected"
            )
        raise SkipFeature(
            f"{ENDPOINTS_VAR} is unset or empty; nothing to filter — set it to "
            f"a comma-separated list of endpoint paths"
        )

    version = installed_version(ctx.engine)
    if ctx.engine == VLLM:
        return _plan_vllm(ctx, endpoints, warnings, version)
    return _plan_sglang(ctx, endpoints, warnings, version)


FEATURE = register(
    NAME,
    level=1,  # O1: no capacity or behavior change beyond the logs the user listed
    engines=(SGLANG, VLLM),
    plan=plan,
    cost="none",
)
