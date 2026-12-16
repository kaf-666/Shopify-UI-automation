# Shopify UI Automation

Shopify / DTC UI automation for **Mondressy, Shirees, Nafori, Monlaura and Gracins**. Each active site
supports two independent production contracts:

> **Lavetir is retired as of 2026-12-15.** It moved to a self-hosted
> storefront and is no longer an active UI automation target. Its profile is
> retained in `configs/sites/lavetir.yaml` with `retired: true` and disabled
> suites for historical reference only; no formal Jenkins job is expected.

| Contract | Per viewport / both | Behavior | CLI |
| --- | ---: | --- | --- |
| Full (`website_smoke_v1`) | 19–22 / 38–44 | Two or three fixed Direct PDP samples with different option models, Search and Browse purchase journeys; cart consistency, price, quantity, multi-item removal and checkout entry | `scripts/run_website_smoke_v1.py` |
| Readonly (`website_smoke_readonly_v1`) | 11 / 22 | One fixed Direct PDP sample, Search and Browse readiness; legal variant selection and ATC availability | `scripts/run_website_smoke_readonly_v1.py` |

Readonly never intentionally clicks ATC, writes/cleans the cart or enters checkout.
Its network Mutation Guard aborts recognized cart writes, including forbidden
redirect targets, and reports `READONLY_MUTATION_VIOLATION`.
The structural `pre_clean` / `cleanup` values `readonly_not_required` do not mean
cleanup ran. Full uses `TRANSACTIONAL_SAFE`: intended cart writes are audited;
unexpected mutations fail the run, recognized high-risk order/payment/account
mutations are blocked before sending, and final cleanup must verify the cart is empty. Full checks
checkout entry only: no payment data, accelerated payment, order submission or
real payment.

Protected browser requests use a single-hop transport with automatic redirects
and retries disabled. Redirect targets are checked before sending. Main-frame
GET redirects (including POST-to-GET Checkout redirects) resume through the
navigation coordinator. Validated script-initiated navigation completes before
the next UI gesture or the end-of-suite barrier, without replaying that gesture.
Redirected POST/PUT/PATCH/DELETE, subresource redirects,
and other redirects outside the permitted signed HTTPS origin set fail closed with
`REQUEST_BOUNDARY_FAILURE`. API cart reads/cleanup reject redirects separately.
A verified same-origin locale form POST keeps its actual cookie updates; its
matching return-page GET is blocked as a network failure and recorded
as `LOCALIZATION_RETURN_READ_SUPPRESSED`, a non-gating side effect. Unknown forms,
different return targets, and account/payment/cart-writing redirects still fail.
An unsigned Google measurement POST-to-GET return in a child frame is also
aborted and separately audited as `GOOGLE_CONVERSION_RETURN_READ_SUPPRESSED`.
This exact HTTPS provider/endpoint rule sends no follow-up request; unknown
providers, paths and writing redirects still fail. The Google pagead
viewthrough-to-1p family additionally requires an identical numeric ad ID.
An unsigned Meta/Facebook `POST https://www.facebook.com/tr/` beacon redirect
back to the exact same `/tr/` path is aborted as
`FACEBOOK_TRACKING_RETURN_READ_SUPPRESSED`; other Facebook paths and hosts stay
closed. A first-party Cloudflare JSD script redirect from
`/cdn-cgi/challenge-platform/scripts/jsd/main.js` to its exact same-origin
versioned copy is released back to the browser and audited as
`CLOUDFLARE_CHALLENGE_SCRIPT_REDIRECT_RELEASED`, non-gating; the JSD oneshot
POSTs are non-business telemetry. Shopify's first-party
`/services/login_with_shop/` Shop auth frame is sent without signing headers
and handled by the browser. Signed document fetches use the 45-second
navigation budget; other signed requests keep the 15-second budget.
During intentional browser disposal, in-flight passive asset reads (including
first-party `/cdn/` resources and the first-party Shopify web-pixel sandbox
document) may be canceled without gating the run. Non-navigation GET/HEAD reads
are non-gating read traffic throughout the active run: navigation can cancel
images, scripts, prefetches or XHR reads, and the business cases still assert the
resulting UI state. Navigation requests and mutation methods remain gating.
First-party telemetry POSTs under `/.well-known/shopify/` and the fixed
`/api/collect`, `/api/event/collect` and `/cdn-cgi/rum` analytics paths are
non-gating in any phase. Third-party fetch/xhr POST monitoring traffic is also
non-gating because the mutation guard owns business writes. After all cases are
complete, remaining non-navigation transport noise during finalization is
counted as non-gating; navigation remains gating and business writes remain
covered by the mutation audit.
The observed main-frame Shop `/accounts/sur` bridge has a separate bounded GET
path: no signing, authorization, referral headers or cookies are sent; only 3xx
responses returning to the same original storefront endpoint are accepted. Source
query parameters must remain unchanged; bounded opaque additions stay in memory.
Shop HTML
is never rendered, and Shop is never added to the signing allowlist. Unknown
endpoints, different return URLs, loops and terminal HTML responses fail closed.
The local Chromium/WebKit regression uses synthetic HTTP(S) servers and dummy
credentials; candidate Jenkins and live storefront acceptance are separate gates.

## Runtime and installation

Python 3.10.9 is verified locally; Jenkins Linux is also verified on Python 3.13.
Desktop uses Playwright Chromium (1440 × 900); mobile uses WebKit / iPhone 14
(390 × 664). This is an emulated profile, not real-device or branded Safari testing.
Runtime dependencies are pinned in `requirements.lock.txt`; the test lock includes
that runtime lock plus pytest. `requirements.txt` lists direct dependencies.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.lock.txt
python -m playwright install chromium webkit
python scripts/validate_site_config.py --all
```

On Unix, activate with `source .venv/bin/activate`. Inject the selected site's
existing credentials into the process environment or Jenkins credentials binding:

| Site | Required variable / credential ID prefix |
| --- | --- |
| Mondressy | `MONDRESSY_US_SHOPIFY_` |
| Shirees | `SHIREES_US_SHOPIFY_` |
| Nafori | `NAFORI_US_SHOPIFY_` |
| Monlaura | `MONLAURA_US_SHOPIFY_` |
| Gracins | `GRACINS_US_SHOPIFY_` |

Each prefix requires `SIGNATURE`, `SIGNATURE_INPUT`, `SIGNATURE_AGENT`. Values,
cookies and signing keys must never be committed or printed. Nafori's Cloudflare
also requires the runner/Jenkins egress to be allowlisted; signed requests from a
non-allowlisted egress receive a Cloudflare `403`. Initial requests are
signed only for the exact HTTPS hosts in `configs/sites/<site>.yaml`; protected
redirects are handled by the boundary described above. Proxy defaults to off;
optional settings are `SHOPIFY_PROXY_SERVER`, `SHOPIFY_PROXY_USERNAME`,
`SHOPIFY_PROXY_PASSWORD`, and `SHOPIFY_PROXY_ENABLED`. Keep values external.
Profiles declare suite capabilities, navigation and supported product options;
validation rejects unsupported configurations before creating a browser. An
optional `pages.home.selectors.blocking_overlay_dismiss` names a first-visit
marketing overlay's real close control; the runtime installs one page-level
handler so a later search, navigation or ATC gesture dismisses it first.

## Run storefront smoke

```powershell
python scripts/run_website_smoke_v1.py --site mondressy --viewport both
python scripts/run_website_smoke_readonly_v1.py --site shirees --viewport both
python scripts/run_website_smoke_readonly_v1.py --site shirees --viewport mobile
python scripts/run_website_smoke_v1.py --site nafori --viewport both
python scripts/run_website_smoke_v1.py --site monlaura --viewport both
python scripts/run_website_smoke_v1.py --site gracins --viewport both
```

Both CLIs accept `--site mondressy|shirees|nafori|monlaura|gracins` and
`--viewport both|desktop|mobile`; viewport defaults to `both`, omitted site uses
`settings.default_site`. Explicit `--run-id` must be unique. CI also supplies
`--run-context`, reserved before smoke. Existing run directories are never reused.
Full has 6 or 9 Direct cases (two or three fixed PDP samples with different
option models), 4 Search, 8 Browse and one multi-item cart case per viewport;
Readonly has 2 Direct (one fixed PDP sample), 4 Search and 5 Browse cases.
Browse waits for the collection's first product link
to become stably actionable, then evaluates up to five visible cards and opens
the first PDP with a visible colour control; size and ATC are then asserted by
the PDP case, so a single-colour or late-hydrating first card does not block the
purchase contract. A partial/fatal run retains executed state without inventing
missing cases.

Full samples come from `pages.product.full_samples` in each site profile. Each
sample declares a `slot`, `url`, `option_model`, and optional `option_profile`
for the control implementation (plugin selector, native radio, grouped picker).
The option model is defined by the product data, not the widget:
`color_variant_*` means Color is a Shopify variant, `*_size_plugin` means Size
is a line-item property, and `*_size_variant` means Size is a Shopify variant.
The same model may be rendered by different controls. Use two samples when a
site does not have all three option models; do not pad a missing model with a
duplicate product. Readonly keeps the original single
`pages.product.direct_urls` sample and is intentionally not expanded.

Full checks the displayed PDP price against the backend cart pre-discount unit
price, then checks the discounted cart unit/subtotal against checkout, and adds
one two-product cart case per site that removes one line and verifies the
remaining product/subtotal. Automatic discounts are accepted and reported as
`discounted_unit` rather than treated as a mismatch. Readonly remains strictly
non-mutating; price/cart consistency applies to Full only. The daily Full job is
the full-chain sample path; keep the four-hour Readonly job read-only. If a
separate weekly deep job is needed, point it at the same site's
`Jenkinsfile.full.<site>` with a weekly cron; do not add cart/checkout to the
Readonly job.

| Exit | Meaning |
| --- | --- |
| 0 | All business cases PASS |
| 1 | FAIL/BLOCKED, runtime failure, cleanup/audit failure or Readonly mutation violation |
| 2 | CLI, viewport, configuration or artifact-directory error |

Full optionally accepts `--traffic-inventory` (read-only network observation).
Shirees/Nafori/Monlaura/Gracins Full CI enable it; Mondressy Full does not. Sanitized
`traffic/requests.jsonl`, `summary.json`, `summary.txt` contain no full headers,
bodies, cookies, query values or checkout tokens. It does not change requests or
observe separate APIRequestContext traffic. Offline validation:
`python scripts/validate_traffic_inventory.py`.

Product size models, shared readiness phases, the single 15-second budget and
bounded diagnostics are documented in [purchase readiness](docs/purchase-readiness.md).
Normal-size selection excludes custom measurements and waits up to five seconds
for a transiently replaced size group after a colour change. A passing rerun does
not replace an earlier failed observation.

## Current-run artifacts and summary

```text
artifacts/website-smoke-v1/<site>/<run_id>/
artifacts/website-smoke-readonly-v1/<site>/<run_id>/
  results.json
  junit.xml
  alert.txt
  summary.html / summary.json / summary.css
  <viewport>/<CASE_ID>-failure.png / .json / .html   # when captured
  <viewport>/<CASE_ID>-trace.zip                     # CI trace on failure
  <viewport>/cart-cleanup.json                       # Full
```

Failed cases write a structured failure packet (`failure.json`), bounded DOM
(`failure.html`), and, in CI, a sanitized Playwright trace. The packet records
the failure-time URL/title, last document HTTP status, console/page errors and
failed requests. `SHOPIFY_TRACE_ON_FAILURE=1` enables the trace locally; the
shared CI smoke step sets it automatically. Traces default to lightweight action
records: per-action screenshots and before/after DOM snapshots stay disabled to
avoid slowing readiness probes, because the failure packet already captures a
screenshot and bounded DOM snapshot. Set `SHOPIFY_TRACE_SCREENSHOTS=1` and/or
`SHOPIFY_TRACE_SNAPSHOTS=1` locally when richer traces are needed.
Failure packets also record step timelines, `failure_layer`, criticality,
attempts and explicit recovery reasons. `alert.txt` is a sanitized digest for
Jenkins failure/recovery notifications. `summary.html` renders layer/recovery
fields and surfaces lifecycle/audit failures above the fold. Each Journey gets
an isolated Page, and Direct samples start from verified empty-cart state.
Only `ACCESS` / `TRANSPORT` / `ENVIRONMENT` case failures are retried once
(never business failures), retaining `first_failure` for triage.

Open `summary.html` next to the local result. It displays identity, validity,
case counts, failures, BLOCKED dependency chains, diagnostics, evidence availability
and lifecycle/audit state. Local reports say `LOCAL_UNVALIDATED`; omitted local
commit/build metadata is `UNKNOWN`, not inferred from another run.

The ten formal CI jobs reserve `artifacts/ci/<run_id>/run_context.json`. Results
carry the exact suite/site/run/SHA/job/build/viewport identity. Schema, stability
and publication consume that explicit path, never latest-file selection. CI
rebuilds the summary from validated frozen results and publishes only:

```text
artifacts/ci/<run_id>/publish/
  <run_id>/results.json
  <run_id>/summary.html / summary.json / summary.css
  <run_id>/<current evidence and optional stability_record.json>
  run_context.json
  publication.json                          # explicit file manifest
```

Choose **the specific Jenkins build → archived artifacts → summary.html**.
The normal HTML artifact link renders the report; Jenkins `view` shows its source.
The page uses no JavaScript,
remote assets or external services; evidence links remain relative to this run.
All candidate files, including the summary, JSONL/NDJSON and unknown suffixes,
are scanned after final writes. Only a passing snapshot is archived, then
acknowledged. Valid business FAIL keeps its current evidence and failing status.
Missing results, identity errors, failed/unused gates, unreadable/linked files
or a failed final scan publish only `publication-failure.json` and a fixed safe
`summary.html` infrastructure report, never historical output.

Snapshots describe **pre-archive** state. Check the same Jenkins build console
for final scan, archive success and `CI publication: ACKNOWLEDGED`; the archived
HTML cannot claim a later acknowledgement. Bootstrap failure summaries explicitly
say identity/gates were not validated. [Summary fields and troubleshooting](docs/run-summary.md)
explain failures, missing evidence and current-run provenance.

Local explicit schema validation (use the actual run path):

```powershell
python scripts/validate_result_schema.py --suite website_smoke_v1 --results artifacts/website-smoke-v1/mondressy/<run_id>/results.json
```

Historical/manual schema tools still support latest-result reading when no path
is provided. That compatibility mode is not used by CI.

## Jenkins jobs and schedules

The ten enabled formal jobs under `Monitoring / Shopify / UI automation` track
`*/main`: five active sites × Full/Readonly. This table records the verified
Jenkins scope on **2026-12-15**. Expressions use the Jenkins scheduler's
configured timezone, not the reader's local timezone; `H` is Jenkins' stable
hashed offset. Recheck UI after operational changes.

| Job | SCM script | Cases (`both`) | Cron | Stability |
| --- | --- | ---: | --- | --- |
| Mondressy - Website Smoke - Full | `Jenkinsfile.full` | 38 | `H H * * *` | Full/both |
| Mondressy - Website Smoke - Readonly | `Jenkinsfile.readonly` | 22 | `H */4 * * *` | None |
| Shirees - Website Smoke - Full | `Jenkinsfile.full.shirees` | 44 | `H 18 * * *` | Full/both |
| Shirees - Website Smoke - Readonly | `Jenkinsfile.readonly.shirees` | 22 | `H 1-23/4 * * *` | None |
| Nafori - Website Smoke - Full | `Jenkinsfile.full.nafori` | 38 | `H 20 * * *` | Full/both |
| Nafori - Website Smoke - Readonly | `Jenkinsfile.readonly.nafori` | 22 | `H 3-23/4 * * *` | None |
| Monlaura - Website Smoke - Full | `Jenkinsfile.full.monlaura` | 38 | `H 19 * * *` | Full/both |
| Monlaura - Website Smoke - Readonly | `Jenkinsfile.readonly.monlaura` | 22 | `H 2-23/4 * * *` | None |
| Gracins - Website Smoke - Full | `Jenkinsfile.full.gracins` | 44 | `H 21 * * *` | Full/both |
| Gracins - Website Smoke - Readonly | `Jenkinsfile.readonly.gracins` | 22 | `H 4-23/4 * * *` | None |

All expose `SMOKE_VIEWPORT=both|desktop|mobile`; each binds only its own three
credential IDs above. Schedules are Jenkins job UI configuration for these
entries. Readonly retains the last 100 builds/artifacts; Full retains 25.
`junit.xml` is published from the current run after the custom result gates pass.
The plain `Jenkinsfile` is retired and fails with `LEGACY_PIPELINE_DISABLED`;
migrate jobs to a fixed site entry above. `Jenkinsfile.smoke-integration-manual`
remains a separate manual legacy pilot and is not part of formal coverage.

The ten thin entries load `ci/smoke_pipeline.groovy` and delegate fixed steps to
`scripts/run_smoke_ci.py`: checkout → environment/dependencies → prepare → browsers
→ static → runtime contract → signed access → smoke → secret → schema → publication.
Smoke failure is preserved while gates and post actions continue. Unix/Windows
use the same Python argv protocol. See [CI ownership and rollback](docs/smoke-ci.md).

## Offline framework regression

Install tests and run the same gate as Jenkins without storefront credentials:

```powershell
python -m pip install -r requirements-test.lock.txt
python -m playwright install chromium webkit
python scripts/run_framework_ci.py --report-dir artifacts/framework-ci/local-unique-id
```

Use a new report directory each time. Checks are compile, full pytest, Runtime
Contract and stability validation, using mocks/synthetic DOM/local HTTP servers.
The Jenkins **Framework - Offline Regression** multibranch job uses
`Jenkinsfile.framework-ci`, publishes JUnit and scanned logs, handles branch/PR
webhooks and cancels superseded builds. GitHub main requires
`continuous-integration/jenkins/pr-merge`; do not bypass it for direct main pushes.
See [framework CI setup and checks](docs/framework-ci.md).

## Historical stability and specialized tools

Only complete Full/both runs enter formal stability history, including valid
business FAIL. Readonly and single-viewport runs do not. Per-build archives are
authoritative; `artifacts/website-smoke-v1/<site>/stability-history.jsonl` is an
ignored workspace cache updated only after archive acknowledgement (idempotent).
History remains separate from current summaries and isolated by site/suite/commit
baseline. Missing cache is not a current-run failure.
`record_stability.py` requires an explicit results path; Jenkins invocations also
require the matching run context. Legacy jobs without a run context must migrate.

```powershell
python scripts/summarize_stability.py --site mondressy --last 10
python scripts/validate_stability.py
python scripts/validate_size_option_resolver.py
```

Legacy/specialized runners remain under `scripts/run_*_cases.py` (smoke, search,
navigation, cart quantity, checkout, Direct PDP and expanded PLP). Their scope
and reporting differ from the two formal contracts. Frozen pilot results remain
in [Lavetir historical observation](docs/lavetir-multi-site-pilot-result.md);
they do not assert current production health. Lavetir is retired and is not an
active site target.
