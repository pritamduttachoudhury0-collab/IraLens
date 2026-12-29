# Getting started

Everything needed to install IraLens, verify the install, and see exactly
which capabilities work on your machine.

## Install

Requirements: Python 3.10+ (3.11 tested), Linux or macOS for the tested path.
Windows setup is provided (`scripts/setup.ps1`) and is untested.

```bash
git clone https://github.com/pritamduttachoudhury0-collab/IraLens.git
cd IraLens
./scripts/setup.sh          # creates .venv, installs IraLens, runs a health check
source .venv/bin/activate
iralens doctor              # what works right now, per capability
iralens install-engine --status  # optional: inspect the bundled/browser installation
```

That is the **latest developed version**: `main` carries every merged
change, and the setup script installs the checkout it was run from. If you
would rather not clone, install the same code straight from GitHub:

```bash
pip install "iralens @ git+https://github.com/pritamduttachoudhury0-collab/IraLens.git"
```

`pip install -e .` from the checkout works too; `./scripts/setup.sh --no-dev`
skips the test tools. The package is not on PyPI yet: the release artifacts
for it are built and attached to every GitHub release, and the publish
workflow is in the repository, but the upload itself needs the project's
PyPI account (see `docs/releasing.md`).

## Prove it works

```bash
iralens search "solar cell efficiency" --limit 5     # keyless web search
iralens read "https://example.com"                   # read one page to clean text
iralens --json doctor                                # honest capability report, as JSON
.venv/bin/python scripts/verify_interfaces.py        # CLI + Python + MCP checks
python -m pytest -q                                  # offline by default; live tests require explicit opt-in
```

`verify_interfaces.py` prints PASS / FAIL / BLOCKED per check: anything that
needs a service your network cannot reach is reported BLOCKED and listed as
unverified, never counted as a pass.

## Your first searches and reads

```bash
iralens search "your query" --limit 5 --json
iralens search-api "your query" --engine bing --cache bypass --timeout 10
iralens read https://en.wikipedia.org/wiki/Web_search_engine --max-chars 4000
iralens task "Find five solar panel suppliers shipping to Assam" --json
iralens research "your question" --rounds 2
```

Then pick your interface: the [CLI and Python examples](../README.md#examples),
the [HTTP API](api.md), or the MCP server (`iralens mcp`; configuration in the
[README MCP example](../README.md#mcp)).

## Capability status

`iralens doctor` is the source of truth for *your* machine. Rough guide for a
fresh install:

| Capability | Works out of the box | Notes |
|---|---|---|
| Keyless search (Bing, Mwmbl, Wikipedia, intent-routed GDELT news) | yes* | *Live availability depends on your network and provider policy. Brave public HTML, Marginalia and DuckDuckGo are configurable opt-ins, not defaults: recent CI captures repeatedly saw CAPTCHA, rate-limit or timeout responses. Outcomes remain visible per provider. |
| Page and PDF reading (local) | yes | Scanned-PDF OCR needs `pdftoppm` + `tesseract` installed. |
| Task mode | yes | Requirements are verified from read source passages; missing evidence is reported, not invented. |
| Research mode | yes | Quality depends on reachable search sources; output is leads, not verdicts. |
| GitHub source | yes | Public data without credentials; `gh` CLI unlocks private repos and code search. |
| RSS / V2EX | yes | Public feeds only. |
| Browser engine (JS rendering, automation) | bundled | No runtime download; `iralens install-engine` optionally downloads a native binary; stealth off by default; stdio-only control. |
| YouTube | when `yt-dlp` is installed | Bundled as a dependency; outages surface as honest health status. |
| Twitter/X, Reddit, Bilibili, XiaoHongShu, LinkedIn, Xueqiu, Boss直聘, Facebook, Instagram | with your credentials/tools | Each source reports honest health with multi-backend fallbacks; no auto-login. |
| Podcast transcription | when `groq_key` is configured | `iralens configure groq_key=...`. |
| HTTP API | yes | `iralens serve`; a non-loopback bind requires a 32+ character token. |
| Docker stack | build on your host | `docker compose up --build -d`; verify on the target host before relying on it. |

## Configuration

`~/.iralens/config.yaml` (or `IRALENS_HOME`), overridable per-key with
`IRALENS_*` environment variables:

```bash
iralens configure groq_key=...            # transcription
iralens configure stealth=true            # engine anti-detection (off by default)
iralens configure proxy=http://...        # engine proxy
```

### Provider mesh: optional free-tier keys

The search mesh works with **zero keys** — Bing and Mwmbl are the general
search defaults, with Wikipedia as a supplemental source. Brave public HTML,
Marginalia and DuckDuckGo remain configurable opt-ins, but are not defaults
because recent CI captures repeatedly returned CAPTCHA, rate-limit or timeout
responses. Mojeek and Google public HTML are also explicit opt-ins. A private
SearXNG instance is added only when configured. Stract is retired from the
defaults; Common Crawl is routed for site-scoped queries. Optional free-tier
keys are *accelerators*, never requirements:

```bash
iralens configure providers               # which lanes are configured + quota state
iralens configure brave_api_key=...       # ~2,000 searches/month
iralens configure tavily_api_key=...      # ~1,000 searches/month
iralens configure google_pse_api_key=...  # reserved: only date+site hard shapes
iralens configure google_pse_cx=...       # (~100/day, guarded)
```

Quota spend is visible in `iralens doctor` and in each search response
(`providers:` diagnostics — see [API reference](api.md)); a lane that hits its
window quota is skipped honestly rather than failing mid-run. Dead pages can
be recovered from the Wayback Machine automatically (`wayback_fallback_enabled`,
on by default) and always say `archive:wayback` with the capture date.

### Self-hosted SearXNG (optional)

IraLens bundles **no** default SearXNG instances: public instances vary in
terms, uptime and privacy, so the lane stays empty until you point it at your
own instance. (`iralens doctor` says `not_configured` for SearXNG until you
do — it never reports the lane healthy while it has no instances.) The repo's
`docker-compose.yml` already defines a private `searxng` service using
`deploy/searxng/settings.yml`, and the IraLens container is wired to it
(`IRALENS_SEARXNG_INSTANCES=http://searxng:8080`). For a host install, run the
instance yourself:

```bash
docker run -d --name iralens-searxng -p 127.0.0.1:8888:8080 \
  -v "$PWD/deploy/searxng/settings.yml:/etc/searxng/settings.yml:ro" \
  docker.io/searxng/searxng:latest

export IRALENS_SEARXNG_INSTANCES="http://127.0.0.1:8888"
export IRALENS_ALLOWED_PRIVATE_HOSTS="127.0.0.1:8888"   # loopback/LAN only
iralens doctor    # SearXNG line should now read: configured
```

Two details matter. First, set a real `secret_key` in your copy of the
settings file before exposing the instance beyond loopback (the shipped
`deploy/searxng/settings.yml` has a placeholder). Second, the instance must
allow the **JSON** format — this is the most common misconfiguration, and many
public instances disable it. In `settings.yml`:

```yaml
search:
  formats:
    - html
    - json
```

The shipped `deploy/searxng/settings.yml` already enables JSON. `doctor` does
not probe the network: `configured` means the instance URL is set, and the
first real search proves reachability (per-instance failures are cooled down
and reported, never hidden).

### Stealth, and answering a challenge

`stealth=true` gives the browser engine one coherent identity for the whole
session: Chrome-shaped request headers (including client hints), a user
agent the page agrees with, and a screen/GPU/canvas fingerprint that does
not change between pages. It also waits out a JavaScript interstitial (the
kind of "Just a moment" page that clears itself once the script runs).

It does **not** forge challenge tokens. An interactive CAPTCHA can be handed
to a human operator, or answered by a separately configured solving service
with your own account and key:

```bash
iralens configure captcha_provider=2captcha     # or: anticaptcha
iralens configure captcha_api_key=...           # your key; never logged
```

The key travels to the engine through the environment, never on a command
line, and it is only ever sent to the solving service you named. By default,
`handoff=ask` (also called `on`) pauses a CAPTCHA or bot-check interstitial
for a human operator. It never bypasses access denials or login walls. If you
turn it off with `--handoff off`, and no solving service is configured, a
challenge is reported as `verification_required` instead of being returned as
content. Example (the original process remains running):

```bash
iralens read https://example.com/protected --json
# in a second terminal, with the same IRALENS_HOME:
IRALENS_CHALLENGE_ANSWER=your-answer iralens challenges resolve <handoff_id> --json
# or, after completing verification yourself:
iralens challenges resolve <handoff_id> --done --json
iralens challenges status <handoff_id> --json
```

The public status and screenshot path never contain the answer. The screenshot
is a bounded DOM approximation, not a pixel-perfect render; iframe and image
limitations are reported. In Python use `lens.read(url, handoff="ask")` and
`lens.challenge_resolve(handoff_id, answer=...)`; the original facade resumes
and `lens.challenge_status(handoff_id)` reports completion. The default is
`ask` (`on`); use `--handoff off` or `challenge.handoff=off` to disable it.
`handoff_timeout` (default 900 seconds) can also be configured explicitly.
Successful reads carry
`read_after_operator_verification_at` in artifact provenance.

For Chrome's TLS and HTTP/2 fingerprints on `https://` requests, install the
optional backend:

```bash
pip install "iralens[stealth]"
```

Without it the engine still works and reports the capability as
unavailable rather than pretending.

Search/read tuning via environment, examples:

```bash
IRALENS_SEARCH_ENGINES=duckduckgo,wikipedia
IRALENS_SEARXNG_INSTANCES="http://127.0.0.1:8888"
IRALENS_ALLOWED_PRIVATE_HOSTS="127.0.0.1:8888"
IRALENS_CACHE_ENABLED=false
IRALENS_PDF_OCR_ENABLED=false
```

The full key list is in `iralens/settings.py`. Session state and caches live
in `~/.iralens/state/`.

## Next steps

- [Search](search.md) — engines, filters, reliability, caching, source policy
- [Reading pages and documents](reading-pages-and-documents.md) — modes, PDF/OCR, errors
- [Task mode](tasks.md) — deliverables, verification and resumable progress
- [Research mode](research.md) — cited reports with provenance and replay
- [API](api.md) — native and Serper-compatible HTTP endpoints
- [Deployment](deployment.md) — the self-hosted Docker stack and operations
