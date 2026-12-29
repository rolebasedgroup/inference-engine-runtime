"""Engine version parsing shared by the version-gated features.

Kept beside :func:`inference_kit.engines.installed_version` in spirit but in
its own module: features compare the parsed tuple against the release that
introduced the mechanism they inject, and none of them should own the parser.
"""

from __future__ import annotations


def parse_version(raw: str | None) -> tuple[int, ...] | None:
    """The leading numeric components of a version string, or ``None``.

    ``"0.19.2rc1"`` -> ``(0, 19, 2)``: a prerelease of X.Y.Z is treated as
    X.Y.Z, which is the right reading for "is this release at least X.Y.Z".
    A feature that *injects* on the strength of that comparison must pair it
    with :func:`is_final_release` when the release in question is the one
    that introduced the mechanism — a prerelease of that cycle may predate
    the merge.
    """
    if not raw:
        return None
    parts = []
    for component in raw.strip().split("."):
        digits = ""
        for char in component:
            if not char.isdigit():
                break
            digits += char
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts) if parts else None


def is_final_release(raw: str | None) -> bool:
    """Whether ``raw`` names a released version: numeric components only.

    A post-release (``0.5.8.post1``) counts as final — it is cut from the
    released X.Y.Z and carries everything that release shipped. False for
    prerelease (``0.5.8rc1``), dev (``0.5.18.dev12+g9f3c``) and local
    (``0.20.2+local``) builds — any of which can be cut before the mechanism
    a feature wants to depend on landed in that cycle.
    """
    if not raw:
        return False
    components = raw.strip().split(".")
    return bool(components) and all(_is_release_component(c) for c in components)


def _is_release_component(component: str) -> bool:
    if component.isdigit():
        return True
    suffix = component.removeprefix("post")
    return suffix != component and suffix.isdigit()
