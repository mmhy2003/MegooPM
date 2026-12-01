# MPM-2 design: HTTP-01 for unclaimed domains, and a "Test (staging)" button

## Goal

A Let's Encrypt certificate can be issued over HTTP-01 for a domain that has no host yet, because the default server now serves the challenge token. In the new-certificate dialog, an admin can run the same request against Let's Encrypt staging first and read Let's Encrypt's own verdict, without saving anything.

## Decisions

| Decision | Choice | Why / what was rejected |
| --- | --- | --- |
| Scope | Both parts in this task, Part 1 built first in its own commits | Your answer. Part 1 fixes the failing issuance by itself. |
| CrowdSec on the challenge path | Skipped on **every plain-HTTP server block** (default server and all generated hosts), by one rule in the shared Lua check | Your answer. Rejected: default server only (hosts with CrowdSec on would still block a renewal during a ban or an AppSec outage), and no exemption. It matches what access lists and maintenance mode already do for this path. |
| Local pre-check (item 7) | Not built | Your answer. It runs inside the worker container, so it can fail where Let's Encrypt succeeds. |
| What the test runs | Full staging issuance (order, challenges, finalize), certificate discarded | From the task. Closest to production. |
| Error text | Read Let's Encrypt's per-domain detail from the failed authorizations | The `acme` library's `ValidationError` has no text, so a failed challenge stores an empty `last_error` today. Fixed once, in the issuer, so real issuance and the test both get it. The plan checks this with a real `acme.errors.ValidationError` in a test. |
| Audit entry for a test | `AuditAction.update`, object type `certificate`, no object id, `meta.action = "test_staging"` | Same pattern as renew (`meta.action = "renew"`). A new enum value would need a database migration for no gain. |
| Response of the test endpoint | New schema `{task_id, task_status}` | Same field names as the sibling `POST /certificates/letsencrypt`. |
| HTTP-01 token files | Removed after each issuance, test or real | Today they are never removed. A test button invites repeated runs. |
| Dialog layout | As in the approved mockup | Your answer. |

## Architecture

### Part 1: nginx

**`infra/nginx/nginx.conf`, default server.** Add, before the `include /data/nginx/default/*.conf;` line:

```nginx
location ^~ /.well-known/acme-challenge/ {
    default_type "text/plain";
    alias /data/certs/_acme-challenge/;
}
```

`^~` wins over the default site's `location /`, so it works in every default-site mode and when no default site is configured. The inline bouncer block of the default server does not change.

**`infra/nginx/lua/megoopm_crowdsec_check.lua`, `M.check(key)`.** After the live-log key is set and before anything else, return without checking when `ngx.var.scheme == "http"` and `ngx.var.uri` starts with `/.well-known/acme-challenge/`. Every caller goes through this function (the default server, `megoopm_crowdsec.lua`, the inline server-rewrite hooks), so there is one rule and no template change.

Why plain HTTP only: every port-80 block of the four host templates and of the default server maps this path to the token folder, never to an upstream. The 443 blocks have no such location, so there the path would reach the proxied app, and it stays checked.

### Part 2: backend

- **`app/core/config.py`**: `acme_staging_directory_url`, default `https://acme-staging-v02.api.letsencrypt.org/directory`. Added to the three compose files and `backend/.env.example` as `ACME_STAGING_DIRECTORY_URL`.
- **`app/services/certs/issuance.py`**: new `build_acme_issuer(*, directory_url, account_email, challenge_type, dns_provider=None) -> AcmeIssuer`. It holds what `build_issuer` does today (DNS propagation check, challenge dir, account key callbacks). The account key is read and written under the `directory_url` it was given, so staging gets its own key and `meta.directory_url` no longer mismatches. `build_issuer(certificate, dns_provider)` keeps its self-signed branch and calls the builder.
- **`app/services/certs/acme_client.py`**:
  - `AcmeIssuer.issue` turns an `acme.errors.ValidationError` into an `AcmeIssuanceError(RuntimeError)` whose text has one line per failed domain: `<domain>: <Let's Encrypt detail>`. Any other error with empty text is re-raised with its class name as text.
  - HTTP-01 token files are recorded when written and deleted in the existing `finally` cleanup.
- **`app/services/certs/dns_credentials.py`**: `build_provider_by_id(db, credential_id)`; `build_provider_for(db, certificate)` delegates to it.
- **`app/tasks/certs.py`**: Celery task `app.tasks.certs.test_issue(domain_names, challenge, account_email, dns_credential_id)`. Its async core takes an injectable session factory and issuer, like `_issue_async`. It builds the DNS provider (DNS-01 only), builds the issuer on the staging directory, calls `issue()` and drops the result. No certificate row, no file under the certs folder, no nginx reload, no event. It never raises: it returns the result below. With `ACME_SELF_SIGNED` on it returns at once with `simulated: true`.
- **`app/services/tasks.py`**: `enqueue_cert_test(...)`.
- **`app/api/routes/certificates.py`**: the DNS-01 credential checks move into a helper used by both routes. New `POST /certificates/letsencrypt/test` (admin-only, 202): validates, writes the audit entry, commits, enqueues.

### Part 2: frontend

- **`lib/api/resources/certificates.ts`**: `certificates.testLetsEncrypt(body)`. `backend/openapi.json` and the generated schema are regenerated.
- **`components/certificates/lib.ts`**: two pure helpers. One builds a signature of what a test covers (domains, challenge, account email, DNS credential). One turns a final `TaskStatus` into `passed`, `failed`, `simulated` or `still running`, with the domains and the error lines.
- **`components/certificates/certificate-dialog.tsx`**, Let's Encrypt tab, as in the approved mockup:
  - Buttons in order: Cancel, **Test (staging)** (outline), Request certificate.
  - Test uses the same `letsEncryptPayload` validation as Save. It posts, then polls with `pollTask` for up to 5 minutes (DNS-01 propagation alone can take 2 minutes; the default 2-minute poll is too short). The poll is aborted when the dialog closes.
  - While a test runs: fields, Test and Request are disabled; Cancel stays enabled. While a save runs: everything is disabled as today.
  - The result box sits above the buttons. Passed: green, lists the domains, says nothing was saved. Failed: red, one line per domain with Let's Encrypt's message. Simulated and still-running: neutral boxes.
  - The result is shown only while the form's signature equals the tested one. It is derived at render time; no effect clears it.
  - A request error (for example 422) shows in the existing form error line. Save never requires a passing test.

## Data and interfaces

`POST /api/v1/certificates/letsencrypt/test`
- Body: `LetsEncryptCertificateCreate` (unchanged).
- 202: `CertificateTestEnqueued {task_id: str, task_status: str}`.
- 422: the same three DNS-01 credential errors as the real endpoint.

Task result, read through `GET /tasks/{id}`:

```json
{"ok": false, "simulated": false, "challenge": "http-01",
 "domain_names": ["app.example.com"],
 "error": "app.example.com: 203.0.113.10: Invalid response from http://…: 404"}
```

Audit entry: actor, `update`, `certificate`, `meta = {action: "test_staging", domain_names, challenge, dns_provider}`.

No database migration. No secret travels in the task arguments: the worker loads the DNS credential by id.

## Error handling and edge cases

- **Token missing**: the catch-all answers a plain 404. Other paths keep the default site's answer (404, 444, redirect, page).
- **Scanners** asking for the challenge path over HTTP now get a 404 from the token folder without a CrowdSec check. Tokens are random and useless without the account key.
- **Challenge folder**: the base config is static and serves `/data/certs/_acme-challenge/`, the path all compose files create. An install that overrides `ACME_HTTP_CHALLENGE_DIR` does not get the catch-all.
- **Rollout**: `nginx.conf` is bind-mounted and the Lua file is in the image, so the change needs a rebuild and a recreated nginx container, on each HA node.
- **HA**: the test task runs on any node's worker. The token is on the shared volume and the result is in the shared Redis.
- **DNS-01 test**: publishes and removes real TXT records at the provider, as real issuance does.
- **Staging equals production** (`ACME_DIRECTORY_URL` already on staging, the dev default): the test reuses the same account. Fine.
- **Task crashes or the worker restarts**: a `FAILURE` state shows as a failed test with the task's error; a lost task ends as "still running" after 5 minutes.
- **Dialog closed during a test**: polling stops; the worker finishes the staging order and discards it.

## Testing

- **nginx, new `infra/nginx/tests/acme-challenge.sh`** (modelled on `static-sites.sh`, offline): for no default site and each of the five modes, an unknown `Host` gets the token with 200, a missing token gets 404, and `/` still gets the mode's own answer.
- **nginx, `bouncer-phase.sh`**: with the client banned, the challenge path answers on the default server (200 for a written token) and is not refused on the access-phase and server-rewrite probes; `/` is still 403.
- **`test_nginx_base_conf.py`**: the default server has the location, before the include.
- **Backend**:
  - Route: admin only; the three credential rules; no certificate row; one audit entry; the task enqueued with the right arguments. The route is added to `test_route_authorization.py`.
  - Task core with an injected issuer: pass, fail with the issuer's message, self-signed mode, nothing written to the certs folder.
  - `build_acme_issuer`: the account key is stored under the directory it was given; `build_issuer` still wires the propagation check for DNS-01 only.
  - Issuer: a real `ValidationError` with two failed authorizations becomes two `domain: detail` lines; HTTP-01 token files are gone after success and after failure.
  - Compose test: `ACME_STAGING_DIRECTORY_URL` is in the three files. OpenAPI stays in sync.
- **Frontend**: the helpers in `lib.test.ts`; in `certificate-dialog.test.tsx` the passed and failed displays, buttons disabled while testing, the result hidden after a domain change, and Save working without a test.
- **Docs updated with the code**: `docs/crowdsec.md` (coverage table and the exemption), `docs/nginx-engine.md` (the default server serves the challenge), the env examples.

## Out of scope

- The local pre-check (item 7).
- Testing an existing certificate or a renewal.
- How the account key is keyed by email (unchanged: the instance's `ACME_ACCOUNT_EMAIL`).
- The challenge path over HTTPS, and IPv6 listeners.
