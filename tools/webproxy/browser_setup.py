#!/usr/bin/env python3
"""
Get the browser WebProxy searches with.

The service needs one Chromium that Playwright can drive. A "full" build of
WebProxy ships that browser inside the program; the slim build does not, and
this is how it is fetched. Both builds arrive here when the browser is missing
or has been deleted.

Why not `playwright install`:

  * It downloads the headless shell as well, which this never launches.
  * Its CDN is unreachable from mainland China, where a search service for
    Chinese engines is most useful.
  * One failure is a stack trace, and the caller here is a button on a status
    page, not a terminal.

So the download is done directly: the official Chrome-for-Testing zip, then the
same zip from npm's Chinese mirror, then a plain error naming both. The
browser lands in a directory beside the program (or in the user's profile),
which is what makes a per-user install possible without administrator rights.

Run it by hand, or from the status page's button:

    python setup-browser.py [--force] [--dir PATH]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

# The Chrome-for-Testing build this Playwright release expects. Read from the
# driver's browsers.json at run time so it can never drift from the package.
BROWSER_NAME = 'chromium'
CFT_CHANNEL = 'chrome-for-testing'

# Where Chrome for Testing publishes each version, in the order tried: Google's
# own CDN first, then npm's mirror, which is reachable from mainland China.
MIRRORS = (
    'https://cdn.playwright.dev/builds/cft/{version}/{platform}/chrome-{platform}.zip',
    'https://cdn.npmmirror.com/binaries/chrome-for-testing/{version}/{platform}/chrome-{platform}.zip',
)

USER_AGENT = 'WebProxy/2.0 (+https://github.com/yinghuaji/juggler)'

# How long one mirror may take before the next is tried.
MIRROR_TIMEOUT_S = 60

# A download that has transferred nothing for this long is abandoned: a stalled
# connection otherwise looks exactly like a slow one for the whole timeout.
STALL_S = 45


class SetupError(Exception):
    """A failure the caller can show as a sentence."""


def platform_tag() -> str:
    """Chrome for Testing's name for this system."""
    if sys.platform.startswith('win'):
        return 'win64' if sys.maxsize > 2**32 else 'win'
    if sys.platform == 'darwin':
        return 'mac-arm64' if os.uname().machine == 'arm64' else 'mac-x64'
    return 'linux64'


def chromium_version() -> str:
    """The Chrome version this Playwright release asks for."""
    import playwright

    driver = Path(playwright.__file__).parent / 'driver' / 'package' / 'browsers.json'
    if not driver.exists():
        raise SetupError('this install of Playwright has no browsers.json; reinstall playwright')
    data = json.loads(driver.read_text(encoding='utf-8'))
    for entry in data.get('browsers', []):
        if entry.get('name') == BROWSER_NAME:
            version = entry.get('browserVersion')
            if version:
                return str(version)
    raise SetupError('browsers.json names no Chromium version')


def playwright_revision() -> str:
    """Playwright's build number for Chromium, which names its cache folder."""
    import playwright

    driver = Path(playwright.__file__).parent / 'driver' / 'package' / 'browsers.json'
    data = json.loads(driver.read_text(encoding='utf-8'))
    for entry in data.get('browsers', []):
        if entry.get('name') == BROWSER_NAME:
            revision = entry.get('revision')
            if revision:
                return str(revision)
    raise SetupError('browsers.json names no Chromium revision')


def install_dir(root: Path) -> Path:
    """
    Where the browser is unpacked.

    Playwright looks for chromium-<revision>/<platform>/chrome, so the folder
    name is its build number, not the Chrome version — a folder named after the
    version is found by nobody and fails to launch with a bare path error.
    """
    return root / f'chromium-{playwright_revision()}'


def already_installed(root: Path) -> Path | None:
    """The browser's executable under root, if it is there and runs."""
    for candidate in root.rglob('chrome.exe' if sys.platform.startswith('win') else 'chrome'):
        if candidate.parent.name.startswith('chrome-') or candidate.parent.name == 'Contents':
            return candidate
        if candidate.parent.name == 'MacOS':
            return candidate
    return None


def download(url: str, destination: Path) -> None:
    """Fetch url into destination, reporting progress on one line."""
    request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    with urllib.request.urlopen(request, timeout=MIRROR_TIMEOUT_S) as response:
        total = int(response.headers.get('Content-Length') or 0)
        written = 0
        last_report = 0.0
        last_data = time.time()
        with open(destination, 'wb') as out:
            while True:
                chunk = response.read(1 << 16)
                if not chunk:
                    break
                out.write(chunk)
                written += len(chunk)
                last_data = time.time()
                now = time.time()
                if now - last_report > 2:
                    last_report = now
                    if total:
                        percent = written * 100 // total
                        sys.stderr.write(f'\r  {percent:3d}%  {written / 1e6:6.1f} / {total / 1e6:.1f} MB')
                    else:
                        sys.stderr.write(f'\r  {written / 1e6:6.1f} MB')
                    sys.stderr.flush()
                if now - last_data > STALL_S:
                    raise SetupError(f'the download stopped making progress after {written / 1e6:.0f} MB')
        sys.stderr.write('\n')
    if total and written != total:
        raise SetupError(f'the download ended early: {written} of {total} bytes')


def unpack(archive: Path, root: Path) -> Path:
    """Extract the browser zip under root, replacing any older copy."""
    target = install_dir(root)
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as bundle:
        bundle.extractall(target)

    # Chrome for Testing's own folder names are the ones the driver asks for on
    # Windows (chrome-win64); the zip is used as it unpacks, so nothing here
    # second-guesses the layout.

    found = already_installed(target)
    if not found:
        raise SetupError('the downloaded archive did not contain a browser')
    # The markers Playwright writes after its own install. Without them it
    # treats the folder as incomplete and refuses to launch it.
    (target / 'INSTALLATION_COMPLETE').write_text('', encoding='utf-8')
    (target / 'DEPENDENCIES_VALIDATED').write_text('', encoding='utf-8')
    return found


def setup(root: Path, force: bool = False) -> Path:
    """
    Make sure a browser is installed under root, and return its executable.

    A browser already there is used as it is, unless force asks for a fresh
    one. Every mirror is tried in turn; only when all of them fail does this
    raise, naming each one and what it said.
    """
    root.mkdir(parents=True, exist_ok=True)
    if not force:
        existing = already_installed(root)
        if existing:
            return existing

    version = chromium_version()
    platform = platform_tag()
    failures: list[str] = []

    with tempfile.TemporaryDirectory(prefix='webproxy-browser-') as scratch:
        archive = Path(scratch) / 'chrome.zip'
        for template in MIRRORS:
            url = template.format(version=version, platform=platform)
            label = 'npm mirror (npmmirror)' if 'npmmirror' in url else 'official CDN'
            sys.stderr.write(f'Downloading Chrome {version} from {label}...\n')
            try:
                download(url, archive)
            except Exception as exc:  # noqa: BLE001 - each mirror's reason is kept
                failures.append(f'{label}: {exc}')
                sys.stderr.write(f'  failed: {exc}\n')
                continue
            try:
                return unpack(archive, root)
            except Exception as exc:  # noqa: BLE001 - reported below
                failures.append(f'{label}: {exc}')
                sys.stderr.write(f'  failed: {exc}\n')

    lines = '\n'.join(f'  - {f}' for f in failures)
    raise SetupError(
        'could not download a browser for WebProxy.\n'
        f'{lines}\n'
        'Check the network (a proxy may be needed), then try again.'
    )


def main() -> int:
    parser = argparse.ArgumentParser(description='Download the browser WebProxy searches with')
    parser.add_argument('--force', action='store_true', help='download again even if a browser is present')
    parser.add_argument(
        '--dir',
        default=os.environ.get('PLAYWRIGHT_BROWSERS_PATH') or str(Path.home() / '.webproxy' / 'ms-playwright'),
        help='where to keep the browser (default: the service\'s own location)',
    )
    args = parser.parse_args()
    try:
        found = setup(Path(args.dir), force=args.force)
    except SetupError as exc:
        sys.stderr.write(f'\n{exc}\n')
        return 1
    sys.stdout.write(f'{found}\n')
    return 0


if __name__ == '__main__':
    sys.exit(main())
