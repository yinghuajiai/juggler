"""
PyInstaller build for WebProxy.

Two products come out of this file:

  * slim  — webproxy.exe alone. It fetches a browser on first use through
            setup-browser.py, from the official CDN or npm's mirror.
  * full  — webproxy.exe plus a Chromium beside it, so a machine with no
            network access to the CDNs can still search.

Both are one directory: Playwright's driver spawns node, which needs its files
on disk, so --onefile would have to unpack them on every start.

    python packaging/webproxy.spec --variant slim
    python packaging/webproxy.spec --variant full --browser PATH

The variant is read from the command line rather than an environment variable
so a build log always says which one it made.
"""

import os
import sys
from pathlib import Path

import PyInstaller.__main__

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent
SERVICE = PROJECT / 'tools' / 'webproxy' / 'server.py'
SETUP = PROJECT / 'tools' / 'webproxy' / 'browser_setup.py'


def parse(argv):
    """--variant and --browser, from the command line or PyInstaller's spec args."""
    variant = 'slim'
    browser = None
    rest = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == '--variant':
            i += 1
            variant = argv[i]
        elif arg.startswith('--variant='):
            variant = arg.split('=', 1)[1]
        elif arg == '--browser':
            i += 1
            browser = Path(argv[i])
        elif arg.startswith('--browser='):
            browser = Path(arg.split('=', 1)[1])
        else:
            rest.append(arg)
        i += 1
    if variant not in ('slim', 'full'):
        raise SystemExit(f'--variant must be slim or full, not {variant!r}')
    return variant, browser, rest


VARIANT, BROWSER, REST = parse(sys.argv[1:])

# Playwright ships a driver directory (node + its JS) that must sit beside the
# package, not inside the archive: the driver resolves its own files by path.
import playwright  # noqa: E402

PLAYWRIGHT_DIR = Path(playwright.__file__).parent

data = [
    # The setup script is part of the program: the status page runs it, and a
    # slim build is useless without it.
    (str(SETUP), '.'),
]

# Playwright's driver, whole. Listed as a tree so node and the package's own
# JS modules come along; PyInstaller's import analysis cannot see a spawned
# node process's dependencies.
data.append((str(PLAYWRIGHT_DIR / 'driver'), 'playwright/driver'))

hidden = [
    'browser_setup',
    'playwright',
    'playwright.sync_api',
    'playwright._impl',
    'playwright._impl._driver',
    'playwright._impl._transport',
    'greenlet',            # Playwright's sync API is built on it
    'pyee',
]

args = [
    str(SERVICE),
    '--name', 'webproxy',
    '--onedir',
    '--console',
    '--noconfirm',
    '--clean',
    '--distpath', str(PROJECT / 'dist' / 'webproxy' / VARIANT),
    '--workpath', str(PROJECT / 'build' / 'webproxy' / VARIANT),
    '--specpath', str(PROJECT / 'build' / 'webproxy' / VARIANT),
    '--paths', str(PROJECT / 'tools' / 'webproxy'),
    '--hidden-import', 'playwright',
    '--hidden-import', 'playwright.sync_api',
    '--hidden-import', 'playwright._impl._driver',
]

for name in hidden:
    args += ['--hidden-import', name]
for source, destination in data:
    args += ['--add-data', f'{source}{os.pathsep}{destination}']

if VARIANT == 'full':
    if not BROWSER or not BROWSER.exists():
        raise SystemExit('--variant full needs --browser pointing at a Playwright browsers directory')

    # BROWSER is a Playwright browsers root, which also holds the headless
    # shell, ffmpeg and the linker check — none of which this ever launches.
    # Only the Chromium folders are bundled, which is most of a full build's
    # weight avoided.
    import shutil
    import tempfile

    stage = Path(tempfile.mkdtemp(prefix='webproxy-bundle-')) / 'ms-playwright'
    stage.mkdir(parents=True)
    copied = []
    for entry in BROWSER.iterdir():
        if entry.is_dir() and entry.name.startswith('chromium-'):
            shutil.copytree(entry, stage / entry.name)
            copied.append(entry.name)
    if not copied:
        raise SystemExit(f'{BROWSER} holds no chromium-* folder to bundle')
    print(f'[webproxy.spec] bundling {", ".join(copied)}', file=sys.stderr)
    args += ['--add-data', f'{stage}{os.pathsep}ms-playwright']

args += REST

print(f'[webproxy.spec] building the {VARIANT} variant', file=sys.stderr)
print(f'[webproxy.spec] project: {PROJECT}', file=sys.stderr)
print(f'[webproxy.spec] service: {SERVICE}', file=sys.stderr)
if BROWSER:
    print(f'[webproxy.spec] browser: {BROWSER}', file=sys.stderr)

PyInstaller.__main__.run(args)
