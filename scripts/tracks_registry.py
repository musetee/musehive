"""Optional read-only story-line registry (`tracks.tsv`). Stdlib only.

TAB-separated, five columns: slug, domain, repos, status, note. Blank lines,
`#` comments and a header row starting with `slug` are skipped.

Path, first one that applies wins (no file -> None, every check is skipped):
    explicit argument          "" disables
    MUSEHIVE_TRACKS_FILE       "", "none" or "off" disables
    MUSERULES_TRACKS
    ${XDG_CONFIG_HOME:-$HOME/.config}/muserules/tracks.tsv
"""
import os
from dataclasses import dataclass, field
from pathlib import Path

COLUMNS = ("slug", "domain", "repos", "status", "note")


@dataclass(frozen=True)
class TracksRegistry:
    path: Path
    tracks: dict = field(default_factory=dict)

    def active_slugs(self):
        return {s for s, t in self.tracks.items() if t["status"].lower() != "archived"}

    def domain_for(self, slug):
        t = self.tracks.get(slug)
        return (t["domain"] or None) if t and t["status"].lower() != "archived" else None


def tracks_path(explicit=None, env=None):
    env = os.environ if env is None else env
    if explicit is not None:
        return Path(explicit).expanduser() if explicit.strip() else None
    if "MUSEHIVE_TRACKS_FILE" in env:
        raw = env["MUSEHIVE_TRACKS_FILE"].strip()
        return None if raw.lower() in ("", "none", "off") else Path(raw).expanduser()
    if raw := env.get("MUSERULES_TRACKS", "").strip():
        return Path(raw).expanduser()
    base, home = env.get("XDG_CONFIG_HOME", "").strip(), env.get("HOME", "").strip()
    root = Path(base) if os.path.isabs(base) else (Path(home) / ".config" if home else None)
    return root / "muserules" / "tracks.tsv" if root else None


def load_tracks(explicit=None, env=None):
    """TracksRegistry, or None when no registry file is configured or readable."""
    path = tracks_path(explicit, env)
    try:
        lines = path.read_text(encoding="utf-8").splitlines() if path and path.is_file() else None
    except (OSError, UnicodeDecodeError):
        lines = None
    if lines is None:
        return None
    tracks = {}
    for line in lines:
        cols = [c.strip() for c in line.split("\t")] + [""] * len(COLUMNS)
        if not cols[0] or cols[0].startswith("#") or cols[0].lower() == "slug":
            continue
        tracks[cols[0]] = dict(zip(COLUMNS[1:], cols[1:len(COLUMNS)]))
    return TracksRegistry(path, tracks)
