# WebProxy

A real browser the AI searches with.

Juggler's `WebSearch` tool asks a chosen list of search backends. This folder
holds a small local service that answers like one of them, by driving a real
Chromium instead of making an HTTP request:

- **No API key, no per-search charge.**
- **One persistent profile** — cookies, logins and history survive restarts, so
  a search engine sees a returning visitor rather than a fresh script.
- **A User-Agent read off the running browser**, so it can never claim a version
  that is not the one being used.
- **One search at a time, at a human pace.** The rate limit is per address and
  per pace; answering several searches concurrently only gets there faster.
- **Loopback only** by default. It can reach any URL as the user, logins
  included, so it belongs on this machine and nowhere else.

## Run it

Windows: double-click `start.bat`.
macOS / Linux: `./start.sh`.

The first run fetches its own Chromium (about 220 MB) if the build did not ship
one. After that it starts in a second or two. It opens
`http://127.0.0.1:8765/ui`, the status page, which also offers the download as a
button.

### The browser download

`browser_setup.py` fetches Chrome for Testing, trying Google's CDN and then
npm's Chinese mirror, and ends with a plain error naming both if neither works.
It installs under `~/.webproxy/ms-playwright`, so no administrator rights are
needed.

## Packaged builds

`packaging/webproxy.spec` makes two, both one-directory:

| Build | Size | Browser |
| --- | --- | --- |
| `--variant slim` | ~140 MB | fetched on first use |
| `--variant full` | ~610 MB | included, works offline |

```
python packaging/webproxy.spec --variant slim
python packaging/webproxy.spec --variant full --browser ~/.webproxy/ms-playwright
```

A full build keeps its browser beside the executable and prefers it over any in
the user's profile.

To start it at login, put a shortcut to `start.bat` in
`%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup`.

## Endpoints

| Endpoint | Returns |
| --- | --- |
| `GET /health` | Liveness, the browser version, the UA, the profile path |
| `GET /search?q=&engine=&n=` | `{engine, query, count, results: [{title, url, snippet}]}` |
| `GET /fetch?url=` | `{url, title, text, links, truncated}` |
| `GET /engines` | Every engine, and whether it has a login |
| `GET /login/<engine>` | Starts a login; returns a QR as a `data:` URL when the site shows one |
| `GET /logout/<engine>` | Clears that site's cookies |
| `GET /ui` | The status page |

Engines: `google`, `bing`, `baidu`, `duckduckgo`, `zhihu`, `weibo`. The last two
need a login; the rest do not.

## Logins

Some sites only show their full results to a signed-in visitor. Open the status
page, press 登录 on that site, and scan the QR (or finish the page). The login
lands in the persistent profile and every later search uses it.

## Connect it to Juggler

Settings → Web search lists the backends in order. Choose **Local browser** and
set its address to `http://127.0.0.1:8765`. The model can then name the engine
it wants with the `engine` argument of `WebSearch`.

## Note on limits

This does not remove search-engine rate limits — nothing can, from one address.
What it does is make each search look like a person's, which is what keeps a
normal working session under the limit.
