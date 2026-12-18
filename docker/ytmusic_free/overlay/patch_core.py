#!/usr/bin/env python3
"""Apply the small ytmusic_free core patches to a Music Assistant installation.

The patches are intentionally best-effort: when a newer Music Assistant version
changes the surrounding code, the script logs a warning and leaves that file
untouched so Music Assistant still starts. The provider itself then still works,
but pasted YouTube Music links may need the stock search by title instead.

Usage: patch_core.py <path to installed music_assistant package>
"""

from __future__ import annotations

import re
import sys
from pathlib import Path


def patch_constants(package: Path) -> str:
    """Add ytmusic to PROVIDERS_WITH_SHAREABLE_URLS."""
    path = package / "constants.py"
    if not path.is_file():
        return "constants.py missing"
    text = path.read_text(encoding="utf-8")
    if '"ytmusic"' in text and "PROVIDERS_WITH_SHAREABLE_URLS" in text:
        # Make sure ytmusic is in the right tuple, not elsewhere in the file.
        if re.search(r"PROVIDERS_WITH_SHAREABLE_URLS\s*=\s*\([^)]*\"ytmusic\"", text):
            return "constants.py already patched"
    pattern = re.compile(r"(PROVIDERS_WITH_SHAREABLE_URLS\s*=\s*\()([^)]*)(\))")
    match = pattern.search(text)
    if not match:
        return "constants.py pattern not found (skipped)"
    body = match.group(2).rstrip()
    new_body = f'{body}, "ytmusic"' if body else '"ytmusic"'
    path.write_text(
        text[: match.start()] + match.group(1) + new_body + match.group(3) + text[match.end() :],
        encoding="utf-8",
    )
    return "constants.py patched"


def patch_uri(package: Path) -> str:
    """Accept OLAK5uy_ playlist-style album ids for ytmusic."""
    path = package / "helpers" / "uri.py"
    if not path.is_file():
        return "helpers/uri.py missing"
    text = path.read_text(encoding="utf-8")
    if 'startswith(("MPRE", "OLAK5uy_"))' in text:
        return "helpers/uri.py already patched"
    old = 'return item_id.startswith("MPRE")'
    if old not in text:
        return "helpers/uri.py pattern not found (skipped)"
    path.write_text(
        text.replace(old, 'return item_id.startswith(("MPRE", "OLAK5uy_"))', 1),
        encoding="utf-8",
    )
    return "helpers/uri.py patched"


def patch_controller(package: Path) -> str:
    """Prefer ytmusic_free when resolving a pasted YouTube Music link."""
    path = package / "controllers" / "music" / "controller.py"
    if not path.is_file():
        return "controllers/music/controller.py missing"
    text = path.read_text(encoding="utf-8")
    if 'candidate_domains = ("ytmusic_free", "ytmusic")' in text:
        return "controllers/music/controller.py already patched"
    old = '''        if media_type not in media_types:
            return SearchResults()
        if search_providers is not None:
            # a scoped search only resolves the URL on the call that targets its service
            matching = next(
                (
                    instance_id
                    for instance_id in search_providers
                    if (prov := self.mass.get_provider(instance_id))
                    and prov.domain == provider_instance_id_or_domain
                ),
                None,
            )
            if matching is None:
                return SearchResults()
            provider_instance_id_or_domain = matching
        try:
            item = await self.get_item(
'''
    new = '''        if media_type not in media_types:
            return SearchResults()
        candidate_domains: tuple[str, ...] = (provider_instance_id_or_domain,)
        if provider_instance_id_or_domain == "ytmusic":
            # Prefer the anonymous ytmusic_free provider, fall back to stock ytmusic
            candidate_domains = ("ytmusic_free", "ytmusic")
        if search_providers is not None:
            # a scoped search only resolves the URL on the call that targets its service
            matching = next(
                (
                    instance_id
                    for instance_id in search_providers
                    if (prov := self.mass.get_provider(instance_id))
                    and prov.domain in candidate_domains
                ),
                None,
            )
            if matching is None:
                return SearchResults()
            provider_instance_id_or_domain = matching
        else:
            for domain in candidate_domains:
                if self.get_provider_instances(domain):
                    provider_instance_id_or_domain = domain
                    break
        try:
            item = await self.get_item(
'''
    if old not in text:
        return "controllers/music/controller.py pattern not found (skipped)"
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    return "controllers/music/controller.py patched"


def main() -> int:
    """Patch the installed package and print a short summary."""
    if len(sys.argv) != 2:
        print("usage: patch_core.py <music_assistant package dir>", file=sys.stderr)
        return 2
    package = Path(sys.argv[1])
    if not (package / "providers").is_dir():
        print(f"ytmusic_free overlay: not a music_assistant package: {package}", file=sys.stderr)
        return 1
    for patcher in (patch_constants, patch_uri, patch_controller):
        try:
            print(f"ytmusic_free overlay: {patcher(package)}")
        except Exception as err:  # noqa: BLE001 - never stop Music Assistant from starting
            print(f"ytmusic_free overlay: {patcher.__name__} failed: {err}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
