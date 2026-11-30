"""
libVLC's plugin cache (`plugins/plugins.dat`), built on the machine that runs it.

**Why music took so long to start.** Without `plugins.dat`, every
`vlc.Instance()` opens all 363 plugin DLLs (133 MB) just to read what each one
does, and on Windows Defender scans each one as it loads. That was the slow
"Starting music…" step at boot. With the cache, libVLC reads one file and
opens only the plugins a song needs, when it plays.

**Why it's built here and not shipped.** VideoLAN's zip carries no cache (its
installer builds one at install time). A cache only counts while each plugin's
size and modified time match, and the updater unpacks a new version with
`zipfile`, which stamps every file with the time it was written, so a cache
made in CI would be stale on every pit. So the cache is built where it runs,
with VideoLAN's own `vlc-cache-gen.exe` (shipped beside libvlc by
`tools/fetch_vlc.py`):

* the updater builds it in a staged version before it goes live
  (`app/update/install.stage`), so the first start after an update is fast;
* the app builds it in the background whenever it finds none (a fresh
  `Setup.exe` install, or a staging that failed to), so the next start is.

Standard library only (the updater imports it); never raises.
"""

from __future__ import annotations

import subprocess
import sys
import threading
from pathlib import Path

TOOL = "vlc-cache-gen.exe"
CACHE = "plugins.dat"
TIMEOUT_S = 300


def has_cache(vlc_dir: Path) -> bool:
    f = Path(vlc_dir) / "plugins" / CACHE
    return f.is_file() and f.stat().st_size > 0


def find_vlc_dir(folder: Path) -> Path | None:
    """The bundled `vlc/` folder inside an installed or staged build."""
    for tool in Path(folder).rglob(TOOL):
        if (tool.parent / "plugins").is_dir():
            return tool.parent
    return None


def build(vlc_dir: Path, timeout: float = TIMEOUT_S) -> tuple[bool, str]:
    """Run `vlc-cache-gen` on `vlc_dir/plugins`. (built, what happened)."""
    vlc_dir = Path(vlc_dir)
    tool, plugins = vlc_dir / TOOL, vlc_dir / "plugins"
    if sys.platform != "win32":
        return False, "not Windows: the system's VLC carries its own cache"
    if not tool.is_file() or not plugins.is_dir():
        return False, f"no {TOOL} beside libvlc (a build from before it was shipped)"
    flags = 0
    flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
    flags |= getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
    try:
        done = subprocess.run([str(tool), str(plugins)], capture_output=True,
                              timeout=timeout, creationflags=flags)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"{TOOL} didn't run: {type(e).__name__}: {e}"
    if has_cache(vlc_dir):
        return True, f"plugin cache built ({(plugins / CACHE).stat().st_size:,} bytes)"
    err = (done.stderr or done.stdout or b"").decode("utf-8", "replace").strip()[:200]
    return False, f"{TOOL} exited {done.returncode} with no cache: {err or 'no output'}"


def build_in_background(vlc_dir: Path) -> threading.Thread | None:
    """Build the cache on a daemon thread when it's missing; None if not needed."""
    if sys.platform != "win32" or has_cache(vlc_dir):
        return None
    t = threading.Thread(target=build, args=(vlc_dir,), name="vlc-cache", daemon=True)
    t.start()
    return t
