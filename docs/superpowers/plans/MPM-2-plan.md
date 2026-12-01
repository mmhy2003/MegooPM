# MPM-2 plan: HTTP-01 for unclaimed domains, and a "Test (staging)" button

**Goal.** HTTP-01 issuance works for a domain that has no host yet. Admins can also run the same request against Let's Encrypt staging from the new-certificate dialog and read Let's Encrypt's own verdict, without saving anything.

**Architecture.**
- **nginx.** The `:80` default server in `infra/nginx/nginx.conf` gets a `^~ /.well-known/acme-challenge/` location aliased to `/data/certs/_acme-challenge/`. The shared Lua check `megoopm_crowdsec_check.lua` skips CrowdSec for that path on plain HTTP. That one rule covers every caller.
- **Backend.**
  - `build_acme_issuer` is pulled out of `build_issuer`. It takes the directory URL as a parameter and stores the account key under that same directory.
  - `AcmeIssuer.issue` turns `acme.errors.ValidationError` into readable per-domain lines and deletes HTTP-01 token files.
  - A Celery task `app.tasks.certs.test_issue` runs a full issuance on the staging directory and discards the certificate. It is reached through `POST /api/v1/certificates/letsencrypt/test`.
- **Frontend.** The dialog posts to that endpoint, polls the task for up to 5 minutes and shows the result above the buttons. The result shows only while the form still matches what was tested.

**Test services.** I add no `megoocolab.toml` step. Every check here runs without a service set:
- Backend tests use an in-memory SQLite database (`tests/conftest.py`). The `*_pg.py` tests skip when no Postgres is reachable, and none are added.
- Frontend tests are vitest.
- The nginx scripts (`infra/nginx/tests/*.sh`) start their own containers with `docker run`. They need a Docker daemon, not Compose.

**Commands used in every step.**
- Backend tests: `cd backend && python -m pytest <paths>`
- Backend lint: `cd backend && ruff check . && ruff format --check .`
- OpenAPI regeneration: `cd backend && python -m scripts.export_openapi`
- Frontend: `cd frontend && npx vitest run <paths>`, `npm run typecheck`, `npm run lint`
- nginx end-to-end: `MSYS_NO_PATHCONV=1 bash infra/nginx/tests/<script>.sh` (needs Docker)

## File map

| File | Change | Responsibility |
| --- | --- | --- |
| `infra/nginx/nginx.conf` | modify | Default server serves the challenge folder |
| `infra/nginx/lua/megoopm_crowdsec_check.lua` | modify | Skip the check for the challenge path on plain HTTP |
| `infra/nginx/tests/acme-challenge.sh` | create | End to end: token served for an unknown Host in every default-site mode |
| `infra/nginx/tests/bouncer-phase.sh` | modify | The challenge path passes for a banned client |
| `backend/tests/test_nginx_base_conf.py` | modify | The location exists, before the include |
| `backend/app/core/config.py` | modify | `acme_staging_directory_url` |
| `docker-compose.yml`, `docker-compose.dev.yml`, `docker-compose.ha.yml` | modify | `ACME_STAGING_DIRECTORY_URL` in the shared env anchor |
| `backend/.env.example`, `.env.example`, `.env.ha.example` | modify | Document the variable |
| `backend/tests/test_compose_acme.py` | create | The variable is in the three compose files; the setting's default |
| `backend/app/services/certs/issuance.py` | modify | `build_acme_issuer`; `build_issuer` delegates to it |
| `backend/app/services/certs/acme_client.py` | modify | `AcmeIssuanceError`, Let's Encrypt detail per domain, HTTP-01 token cleanup |
| `backend/tests/test_certs_issuance.py` | modify | Builder and issuer tests |
| `backend/app/services/certs/dns_credentials.py` | modify | `build_provider_by_id` |
| `backend/app/tasks/certs.py` | modify | `_test_issue_async` and the `test_issue` task |
| `backend/app/services/tasks.py` | modify | `enqueue_cert_test` |
| `backend/tests/test_certs_staging_test.py` | create | Task core, provider-by-id, eager enqueue |
| `backend/app/schemas/certificate.py` | modify | `CertificateTestEnqueued` |
| `backend/app/api/routes/certificates.py` | modify | Shared DNS-01 credential check; `POST /letsencrypt/test` |
| `backend/tests/test_certs_api.py`, `backend/tests/test_route_authorization.py` | modify | Route tests; role table |
| `backend/openapi.json`, `frontend/src/lib/api/generated/schema.ts` | regenerate | Contract |
| `frontend/src/lib/api/resources/certificates.ts`, `frontend/src/lib/api/index.ts` | modify | `certificates.testLetsEncrypt`, `CertificateTestEnqueued` type |
| `frontend/src/components/certificates/lib.ts`, `lib.test.ts` | modify | `stagingTestSignature`, `stagingTestOutcome` |
| `frontend/src/components/certificates/certificate-dialog.tsx`, `certificate-dialog.test.tsx` | modify | Button, polling, result box |
| `docs/nginx-engine.md`, `docs/crowdsec.md` | modify | Default server serves the challenge; the exemption |

---

## Steps

### 1. nginx: the default server serves ACME HTTP-01 tokens for unclaimed hosts

**Files:** `infra/nginx/nginx.conf`, `backend/tests/test_nginx_base_conf.py`, `infra/nginx/tests/acme-challenge.sh` (new), `docs/nginx-engine.md`.

**Test first.** Add this to `backend/tests/test_nginx_base_conf.py`. `_default_server()` already returns the text from `listen 80 default_server;` up to the include, so a match there proves the location comes before the include:

```python
def test_the_default_server_serves_acme_challenges_before_the_default_site() -> None:
    # A domain with no host yet must still pass HTTP-01; `^~` beats the default
    # site's `location /` in every mode.
    block = _default_server()
    assert re.search(
        r"location \^~ /\.well-known/acme-challenge/ \{\s*"
        r'default_type "text/plain";\s*'
        r"alias /data/certs/_acme-challenge/;\s*\}",
        block,
    )
```

Run `cd backend && python -m pytest tests/test_nginx_base_conf.py`. Expected: the new test fails.

**Implement.** In the default server of `infra/nginx/nginx.conf`, after the `location = /healthz { … }` block and before the include comment, add Code A. Leave the `server_rewrite_by_lua_block` untouched.

Run the same command. Expected: it passes.

**End to end.** Create `infra/nginx/tests/acme-challenge.sh` from Code C and make it executable. It works like `static-sites.sh` (offline, no CrowdSec):
- It renders every default-site mode with the real backend renderer.
- It swaps each mode into `/data/nginx/default` inside the container and reloads nginx.
- For an unknown `Host`, it checks that the token answers 200 with its body, that a missing token answers 404, and that `/` still gets that mode's own answer.

Run `MSYS_NO_PATHCONV=1 bash infra/nginx/tests/acme-challenge.sh`. Expected: the last line is `PASS acme-challenge`. On the pre-change `nginx.conf`, the token probes fail. You can check this with `git stash push -m mpm2-check -- infra/nginx/nginx.conf`, then restore it with `git stash apply` and drop that entry by its tag.

**Docs.** In `docs/nginx-engine.md`, below the `megoopm-default.conf` paragraph that ends "OpenResty serves its own welcome page instead.", add:

> The default server also serves `/.well-known/acme-challenge/` from `/data/certs/_acme-challenge/` (a `^~` location in the base config, so it wins over the default site in every mode). A Let's Encrypt HTTP-01 certificate can therefore be issued for a domain that has no host yet. The path is static: an install that overrides `ACME_HTTP_CHALLENGE_DIR` does not get this catch-all. `infra/nginx/tests/acme-challenge.sh` checks it end to end.

**Commit:** `feat(nginx): the default server serves ACME HTTP-01 tokens for unclaimed domains`

### 2. CrowdSec: never check the ACME challenge path on plain HTTP

**Files:** `infra/nginx/lua/megoopm_crowdsec_check.lua`, `infra/nginx/tests/bouncer-phase.sh`, `docs/crowdsec.md`.

**Test first: `bouncer-phase.sh`.**
1. Write a token before the first `start_nginx`, right after `mkdir -p "$WORK/nginx/conf.d/stream" "$WORK/nginx/default"`:

   ```bash
   # An HTTP-01 token, served by the default server's challenge location.
   mkdir -p "$WORK/certs/_acme-challenge"
   echo PROBE-TOKEN > "$WORK/certs/_acme-challenge/probe-token"
   chmod -R a+rX "$WORK"
   ```

2. In section 7 (the ban on the default server), after the `/healthz` expectation, add Code D.

Run `MSYS_NO_PATHCONV=1 bash infra/nginx/tests/bouncer-phase.sh`. Expected: the four new lines FAIL with 403, and the script exits 1.

**Implement.** In `M.check(key)`:
- Add the `ACME_CHALLENGE` constant and the early return from Code B.
- The return goes after the `if key then … end` block, so the live log key is still set, and before the `csmod` lookup.
- Update the module header comment: the check skips the ACME HTTP-01 path on plain HTTP, because every port-80 server maps it to the token folder and never to an upstream.

Run the script again. Expected: `PASS`, including `ban, server-rewrite / still refused`, which is the 403 on `/`.

**Docs (`docs/crowdsec.md`).**
- In the "Server block | Enforces | Hook" table, change the default-server row to `always, except /healthz and the ACME challenge path`.
- After the "AppSec fails closed there too." paragraph, add:

> **The ACME challenge path is never checked over plain HTTP.** `megoopm_crowdsec_check.lua` returns early for `/.well-known/acme-challenge/` when the scheme is `http`, on every server that calls it: the default server, proxy, redirection and 404 hosts, and static sites. Every port-80 block maps that path to the token folder, never to an upstream, so a ban or an AppSec outage cannot fail a Let's Encrypt validation or renewal. Access lists and maintenance mode already leave this path open. Tokens are random and useless without the account key. Over HTTPS the path reaches the host's app and stays checked.

- In the paragraph about `bouncer-phase.sh`, add "and the ACME challenge path for a banned client" to its list.

**Commit:** `feat(crowdsec): never check the ACME challenge path on plain HTTP`

### 3. Backend: ACME_STAGING_DIRECTORY_URL setting

**Files:** `backend/app/core/config.py`, `docker-compose.yml`, `docker-compose.dev.yml`, `docker-compose.ha.yml`, `backend/.env.example`, `.env.example`, `.env.ha.example`, `backend/tests/test_compose_acme.py` (new).

**Test first.** Create `backend/tests/test_compose_acme.py` from Code E. Run `cd backend && python -m pytest tests/test_compose_acme.py`. Expected: 4 failures (the setting is missing, and the line is absent from the three files).

**Implement.**
1. In `config.py`, below `acme_directory_url`, add:
   ```python
   # Directory the "Test (staging)" button issues against. Never stored: the
   # test discards its certificate. Its account key is kept apart from the
   # production one (keyed by this URL).
   acme_staging_directory_url: str = "https://acme-staging-v02.api.letsencrypt.org/directory"
   ```
2. In each compose file, put this line directly below `ACME_DIRECTORY_URL:` in the shared env anchor (`x-backend-env` in the dev and prod files, `x-app-env` in the HA file), so the backend and the worker both get it:
   `ACME_STAGING_DIRECTORY_URL: ${ACME_STAGING_DIRECTORY_URL:-https://acme-staging-v02.api.letsencrypt.org/directory}`
3. In `backend/.env.example`, below `ACME_DIRECTORY_URL=…`, add:
   ```
   # Directory the certificate dialog's "Test (staging)" button issues against.
   ACME_STAGING_DIRECTORY_URL=https://acme-staging-v02.api.letsencrypt.org/directory
   ```
4. In `.env.example` and `.env.ha.example`, below the commented `# ACME_DIRECTORY_URL=` line, add `# ACME_STAGING_DIRECTORY_URL=https://acme-staging-v02.api.letsencrypt.org/directory`.

Run `cd backend && python -m pytest tests/test_compose_acme.py tests/test_compose_config.py`. Expected: pass. `test_compose_config` skips when Docker is missing.

**Commit:** `feat(certs): ACME_STAGING_DIRECTORY_URL setting`

### 4. Backend: build_acme_issuer, with the account key stored under the directory actually used

**Files:** `backend/app/services/certs/issuance.py`, `backend/tests/test_certs_issuance.py`.

**Test first.** Append the tests in Code F to `test_certs_issuance.py`. Run `cd backend && python -m pytest tests/test_certs_issuance.py`.

Expected failures:
- an ImportError for `build_acme_issuer`;
- once that exists, the `meta.directory_url` test fails, because the key is still stored under `settings.acme_directory_url`.

**Implement** Code G in `issuance.py`:
- Add the new builder `build_acme_issuer(*, directory_url, account_email, challenge_type, dns_provider=None) -> AcmeIssuer`.
- `build_issuer` keeps its self-signed branch and delegates to the builder.
- Add `build_acme_issuer` to `__all__`.

The account key callbacks use the `directory_url` the builder received. The email part of the key stays `settings.acme_account_email` (unchanged, by design).

Run the same command. Expected: all pass. That includes the existing `test_build_issuer_wires_propagation_check_only_for_dns01` and `test_the_propagation_check_follows_the_configured_mode`.

**Commit:** `refactor(certs): build_acme_issuer keyed by the directory it issues against`

### 5. Backend: Let's Encrypt's own error per domain, and HTTP-01 token cleanup

**Files:** `backend/app/services/certs/acme_client.py`, `backend/tests/test_certs_issuance.py`.

**Test first.** Append Code H to `test_certs_issuance.py`. The tests build a real `acme.errors.ValidationError` from real `acme.messages` objects, and use a fake ACME client to check that the token files are gone after success and after failure.

If a constructor in `acme.messages` rejects a keyword in your installed version, read it with `python -c "import inspect, acme.messages as m; print(inspect.getsource(m.ChallengeBody))"`, and likewise for `Authorization`, `AuthorizationResource` and `Error`. Adapt only the fixture, not the assertions.

Run `cd backend && python -m pytest tests/test_certs_issuance.py`. Expected failures:
- an ImportError for `AcmeIssuanceError`;
- then: the empty error text, and token files left on disk.

**Implement** Code I in `acme_client.py`:
- `AcmeIssuanceError(RuntimeError)` and `_describe_failed_authorizations`.
- `issue()` becomes a wrapper around the current body, renamed `_issue()`. It maps `ValidationError` to one line per domain (`<domain>: <detail>`), and re-raises any other error with empty text as `AcmeIssuanceError(<class name>)`.
- `_provision_challenge` records `(token path, validation)` for HTTP-01 in `cleanups`.
- `_cleanup_challenges` unlinks those paths for HTTP-01 and keeps the DNS-01 behaviour.
- Add `AcmeIssuanceError` to `__all__`, and update the class docstring: tokens are removed after each issuance.

`issue_for_certificate` stores `str(exc)` in `meta.last_error`, so real issuance now records the text with no other change.

Run the same command. Expected: all pass, including the two existing DNS-01 provisioning tests.

**Commit:** `fix(certs): record Let's Encrypt's own message for failed challenges and remove HTTP-01 tokens`

### 6. Backend: the test_issue Celery task (staging issuance, result discarded)

**Files:** `backend/app/services/certs/dns_credentials.py`, `backend/app/tasks/certs.py`, `backend/app/services/tasks.py`, `backend/tests/test_certs_staging_test.py` (new).

**Test first.** Create `backend/tests/test_certs_staging_test.py` from Code J. Run `cd backend && python -m pytest tests/test_certs_staging_test.py`. Expected: ImportErrors for `build_provider_by_id`, `_test_issue_async` and `enqueue_cert_test`.

**Implement** Code K:
1. `dns_credentials.build_provider_by_id(db, credential_id)`. `build_provider_for(db, certificate)` keeps its "Certificate has no DNS credential…" message for a missing id and otherwise delegates. Add it to `__all__`.
2. In `app/tasks/certs.py`:
   - `_test_issue_async(domain_names, challenge, account_email, dns_credential_id, *, session_factory=None, issuer=None) -> dict`. It never raises. With `settings.acme_self_signed` it returns `ok/simulated` at once. It opens a database engine only for DNS-01 when no factory is given, and calls `issue()` and drops the result.
   - The task `@celery_app.task(name="app.tasks.certs.test_issue") def test_issue(domain_names, challenge, account_email=None, dns_credential_id=None) -> dict`.
   - Add `test_issue` to `__all__`, and note the new task in the module docstring.
3. In `app/services/tasks.py`, `enqueue_cert_test(*, domain_names, challenge, account_email, dns_credential_id) -> TaskEnqueued`, with `test_issue` imported next to `issue_certificate`.

Rules:
- Tests import the task module as `from app.tasks import certs as cert_tasks`, never `from … import test_issue`, so pytest never sees a `test_*` name.
- The result is `{ok, simulated, challenge, domain_names, error}`.
- No certificate row, no file under the certs folder, no nginx reload, no `publish`.

Run the same command. Expected: pass. Then run `cd backend && python -m pytest tests/test_tasks.py tests/test_certs_issuance.py tests/test_dns_credentials_api.py`. Expected: pass.

**Commit:** `feat(certs): Celery task that runs an issuance on Let's Encrypt staging and discards it`

### 7. Backend: POST /certificates/letsencrypt/test

**Files:** `backend/app/schemas/certificate.py`, `backend/app/api/routes/certificates.py`, `backend/tests/test_certs_api.py`, `backend/tests/test_route_authorization.py`, `backend/openapi.json`.

**Test first.**
- Append Code L to `test_certs_api.py`.
- In `test_route_authorization.py`, after `("POST", "/api/v1/certificates/letsencrypt"): "admin",`, add `("POST", "/api/v1/certificates/letsencrypt/test"): "admin",`.

Run `cd backend && python -m pytest tests/test_certs_api.py tests/test_route_authorization.py`. Expected: the new route tests fail with 404/405, and the authorization table test fails because the route is missing.

**Implement** Code M:
1. `CertificateTestEnqueued(BaseModel)` with `task_id: str` and `task_status: str`, added to `__all__`.
2. In the routes module:
   - Move the DNS-01 credential checks into `_dns_provider_of(db, payload) -> str | None`. Keep the same three 422 messages.
   - `request_letsencrypt_certificate` calls the helper and does nothing else differently.
3. The new handler `request_letsencrypt_staging_test` (no `test_` prefix in app code):
   - It is registered with `@router.post("/letsencrypt/test", response_model=CertificateTestEnqueued, status_code=202)` and placed after the `/letsencrypt` handler.
   - It validates, then writes the audit entry (`AuditAction.update`, `object_type="certificate"`, no `object_id`, `meta={"action": "test_staging", "domain_names", "challenge", "dns_provider"}`), then commits, then calls `task_service.enqueue_cert_test(...)`.
   - It never touches `cert_service`.
4. Add the new line to the module docstring's endpoint list.

Run the same command. Expected: pass. The tests run on SQLite, which has no `certificates` table, so a 202 there also proves no row was written.

**Contract.** Run `cd backend && python -m scripts.export_openapi`, then `cd backend && python -m pytest tests/test_openapi.py`. Expected: pass.

Then run the whole backend suite and lint: `cd backend && python -m pytest`, then `ruff check . && ruff format --check .`.

**Commit:** `feat(certs): POST /certificates/letsencrypt/test runs the request on staging`

### 8. Frontend: API client and pure helpers for the staging test

**Files:** `frontend/src/lib/api/generated/schema.ts` (regenerated), `frontend/src/lib/api/resources/certificates.ts`, `frontend/src/lib/api/index.ts`, `frontend/src/components/certificates/lib.ts`, `frontend/src/components/certificates/lib.test.ts`.

**Regenerate.** Run `cd frontend && npm run gen:api`. `schema.ts` now has `CertificateTestEnqueued` and the new path.

**Test first.** Append Code N to `lib.test.ts`, and extend its import with `stagingTestOutcome` and `stagingTestSignature`. Run `cd frontend && npx vitest run src/components/certificates/lib.test.ts`. Expected: fails (the exports are missing).

**Implement.**
1. In `resources/certificates.ts`:
   - Add `export type CertificateTestEnqueued = Schemas["CertificateTestEnqueued"];`.
   - Add the client method: `/** Run the same request on Let's Encrypt staging; nothing is saved. Poll the `task_id`. */ testLetsEncrypt: (body: LetsEncryptCertificateCreate) => api.post<CertificateTestEnqueued>(`${BASE}/letsencrypt/test`, body),`
   - Export the type from `lib/api/index.ts`, beside the other certificate types (the block that ends at line 45).
2. In `components/certificates/lib.ts`, add Code O: `stagingTestSignature`, `StagingTestOutcome` and `stagingTestOutcome`. Import `TaskStatus` from `@/lib/api`.

Run the vitest command again, then `cd frontend && npm run typecheck && npm run lint`. Expected: pass.

**Commit:** `feat(frontend): staging test client and result helpers`

### 9. Frontend: the "Test (staging)" button and result in the new-certificate dialog

**Files:** `frontend/src/components/certificates/certificate-dialog.tsx`, `frontend/src/components/certificates/certificate-dialog.test.tsx`.

**Test first.** Add the tests in Code P to `certificate-dialog.test.tsx`:
- passed;
- failed;
- disabled while testing;
- the result hidden after a domain change;
- Save without a test.

Run `cd frontend && npx vitest run src/components/certificates/certificate-dialog.test.tsx`. Expected: the new tests fail (there is no "Test (staging)" button).

**Implement** Code Q:
1. Factor the validation in `submitLetsEncrypt` into `validLetsEncrypt()`, which sets the error and returns the body or `null`. Save and Test both use it.
2. New state:
   - `testing`;
   - `testResult: {signature, outcome} | null`;
   - `testAbort = useRef<AbortController | null>(null)`, with an unmount effect that aborts it. The dialog is mounted only while open, so closing it stops polling.
3. `testLetsEncrypt()`:
   - It posts with `certificates.testLetsEncrypt`, then calls `pollTask(task_id, { timeoutMs: STAGING_TEST_TIMEOUT_MS /* 5 min */, signal })`.
   - It stores `{signature: <signature when the test started>, outcome: stagingTestOutcome(status)}`.
   - A request error goes to the existing `error` line. An `AbortError` is ignored.
4. The shown outcome is derived at render time: `testResult && testResult.signature === stagingTestSignature(current form) ? testResult.outcome : null`. No effect clears it.
5. Disabled states:
   - Every Let's Encrypt field, Test and Request use `disabled={saving || testing}`.
   - Cancel keeps `disabled={saving}`.
6. Footer order: Cancel (outline), **Test (staging)** (`variant="outline"`, label `Testing…` while running), Request certificate.
7. The `StagingTestResultBox` component shows the result in a box above the error line and the footer, with the texts from Code Q.

Run the vitest command again, then `cd frontend && npm test && npm run typecheck && npm run lint`. Expected: pass.

**Commit:** `feat(frontend): "Test (staging)" button in the new-certificate dialog`

---

## Final verification

1. Backend:
   ```
   cd backend && python -m pytest && ruff check . && ruff format --check .
   ```
   All green. `test_openapi.py` confirms `openapi.json` is in sync.
2. Frontend:
   ```
   cd frontend && npm test && npm run typecheck && npm run lint
   ```
3. nginx (Docker):
   ```
   MSYS_NO_PATHCONV=1 bash infra/nginx/tests/acme-challenge.sh
   MSYS_NO_PATHCONV=1 bash infra/nginx/tests/bouncer-phase.sh
   MSYS_NO_PATHCONV=1 bash infra/nginx/tests/static-sites.sh
   ```
   Expect `PASS acme-challenge`, `PASS`, and `PASS static-sites`. The last one is a regression check of the shared `nginx.conf`.
4. Manual (dev stack, `make up`, `ACME_SELF_SIGNED=true`): open Certificates → New certificate, fill in the form and press **Test (staging)**. The neutral "Simulated test" box appears. Change a domain and the box disappears. **Request certificate** still works without a test.

Rollout note (from the design): `nginx.conf` is bind-mounted and the Lua file is in the image. Rebuild the image and recreate the nginx container on every HA node.

---

## Code reference

### Code A: the default server's challenge location (`infra/nginx/nginx.conf`)

```nginx
        # ACME HTTP-01 tokens for domains no host claims yet, so a Let's
        # Encrypt certificate can be issued before its host exists. `^~` wins
        # over the default site's `location /` in every mode. The folder is
        # on the shared volume, so every HA node answers. A missing token is a
        # plain 404. The CrowdSec check skips this path over plain HTTP (see
        # megoopm_crowdsec_check.lua).
        location ^~ /.well-known/acme-challenge/ {
            default_type "text/plain";
            alias /data/certs/_acme-challenge/;
        }
```

### Code B: the Lua exemption (`infra/nginx/lua/megoopm_crowdsec_check.lua`)

```lua
-- Every plain-HTTP server block maps this path to the ACME token folder and
-- never to an upstream (the host templates and the default server alike), so
-- checking it can only fail a Let's Encrypt validation: during a ban, or while
-- AppSec is down (it fails closed). Over HTTPS the path reaches the host's
-- app, and stays checked.
local ACME_CHALLENGE = "/.well-known/acme-challenge/"

function M.check(key)
    if key then
        pcall(function() ngx.var.mgm_key = key end)
    end
    if ngx.var.scheme == "http"
        and string.sub(ngx.var.uri, 1, #ACME_CHALLENGE) == ACME_CHALLENGE then
        return
    end
    local csmod = _G.megoopm_crowdsec
    -- … unchanged from here …
```

### Code C: `infra/nginx/tests/acme-challenge.sh`

```bash
#!/usr/bin/env bash
# End-to-end check that the default server answers ACME HTTP-01 challenges for
# hosts MegooPM does not know, in every default-site mode: the real default-site
# template rendered by the backend, run by the nginx image, probed with curl on
# an internal network. Offline, no CrowdSec.
#
# The working tree's backend code, nginx.conf and Lua are mounted over the
# images' copies, and both images are rebuilt first, so a run always tests what
# is on disk. Exit status is the verdict.
#
#   MSYS_NO_PATHCONV=1 bash infra/nginx/tests/acme-challenge.sh
set -euo pipefail

# `pwd -W` gives Docker Desktop a Windows path under Git Bash; plain pwd elsewhere.
REPO="$(cd "$(dirname "$0")/../../.." && { pwd -W 2>/dev/null || pwd; })"
NET=megoopm-acme-probe
NGINX_IMAGE=megoopm-nginx-probe
BACKEND_IMAGE=megoopm-backend-probe
WORK="$(mktemp -d)"
# Docker Desktop cannot mount a Git Bash /tmp path; cygpath gives it the Windows one.
WORK_MOUNT="$(cygpath -m "$WORK" 2>/dev/null || echo "$WORK")"
CONTAINERS="ac-nginx ac-client"
TOKEN=probe-token-0123456789

cleanup() {
  # shellcheck disable=SC2086
  docker rm -f -v $CONTAINERS >/dev/null 2>&1 || true
  # The renderer writes as root; remove its files from a container.
  docker run --rm --entrypoint sh -v "$WORK_MOUNT:/w" "$NGINX_IMAGE" -c 'rm -rf /w/data' \
    >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT
cleanup
mkdir -p "$WORK"

docker build -q -t "$NGINX_IMAGE" "$REPO/infra/nginx" >/dev/null
docker build -q -t "$BACKEND_IMAGE" "$REPO/backend" >/dev/null
docker network create --internal "$NET" >/dev/null

fail() { echo "FAIL  $1"; exit 1; }
ok() { echo "ok    $1"; }

# --- every default-site mode, rendered once, plus a token -------------------------
cat > "$WORK/render.py" <<'EOF'
import os

from app.services.nginx import render_default_site
from app.services.nginx.state import DefaultSiteSpec, DesiredState

MODES = {
    "none": None,
    "congratulations": DefaultSiteSpec(mode="congratulations"),
    "not_found": DefaultSiteSpec(mode="not_found"),
    "no_response": DefaultSiteSpec(mode="no_response"),
    "redirect": DefaultSiteSpec(mode="redirect", redirect_url="https://elsewhere.test/"),
    "custom_page": DefaultSiteSpec(mode="custom_page", html="<p>CUSTOM-PAGE</p>"),
}
for sub in ("nginx/conf.d/stream", "nginx/default", "certs/_acme-challenge"):
    os.makedirs(f"/out/data/{sub}", exist_ok=True)
with open("/out/data/certs/_acme-challenge/probe-token-0123456789", "w") as fh:
    fh.write("TOKEN-BODY\n")
for name, site in MODES.items():
    out = f"/out/data/modes/{name}"
    os.makedirs(out, exist_ok=True)
    for file, body in render_default_site(DesiredState(default_site=site)).items():
        with open(f"{out}/{file}", "w") as fh:
            fh.write(body)
EOF
MSYS_NO_PATHCONV=1 docker run --rm --user 0 --entrypoint python \
  -e DATABASE_URL=postgresql+asyncpg://probe:probe@localhost/probe -e PYTHONPATH=/app \
  -v "$REPO/backend/app:/app/app:ro" -v "$WORK_MOUNT/render.py:/render.py:ro" \
  -v "$WORK_MOUNT:/out" "$BACKEND_IMAGE" /render.py
[ -f "$WORK/data/modes/redirect/megoopm-default.conf" ] || fail "the backend rendered no default site"

# --- nginx -------------------------------------------------------------------------
# File by file, not the directory: the entrypoint writes into /etc/nginx/lua.
LUA=()
for f in "$REPO"/infra/nginx/lua/*.lua; do
  LUA+=(-v "$f:/etc/nginx/lua/$(basename "$f"):ro")
done
MSYS_NO_PATHCONV=1 docker run -d --name ac-nginx --network "$NET" \
  -e NODE_ID=probe -e REDIS_URL=redis://localhost:6379/0 "${LUA[@]}" \
  -v "$REPO/infra/nginx/nginx.conf:/etc/nginx/nginx.conf:ro" \
  -v "$WORK_MOUNT/data:/data" "$NGINX_IMAGE" >/dev/null
docker run -d --name ac-client --network "$NET" --entrypoint sleep curlimages/curl:8.11.1 600 >/dev/null

probe() { # host path -> "<status> <location>" then the body
  docker exec ac-client sh -c \
    "curl -s -o /tmp/body -w '%{http_code} %{redirect_url}' -H 'Host: $1' 'http://ac-nginx$2'; echo; cat /tmp/body 2>/dev/null" \
    || true
}
for _ in $(seq 30); do
  [ "$(probe unknown.test /healthz | head -1 | cut -d' ' -f1)" = 200 ] && break
  sleep 0.5
done

check() { # label host path status [body-grep] [location-suffix]
  local out status body
  out="$(probe "$2" "$3")"
  status="$(echo "$out" | head -1 | cut -d' ' -f1)"
  body="$(echo "$out" | tail -n +2)"
  [ "$status" = "$4" ] || { docker logs --tail 20 ac-nginx 2>&1 | tail -20; fail "$1: expected $4, got $status"; }
  if [ -n "${5:-}" ]; then
    echo "$body" | grep -q -- "$5" || fail "$1: body lacks \"$5\": $(echo "$body" | head -3)"
  fi
  if [ -n "${6:-}" ]; then
    case "$(echo "$out" | head -1 | cut -d' ' -f2)" in
      *"$6") ;;
      *) fail "$1: redirect does not end in $6: $(echo "$out" | head -1)" ;;
    esac
  fi
  ok "$1 ($status)"
}

use_mode() { # mode
  docker exec ac-nginx sh -c \
    "rm -f /data/nginx/default/* && cp /data/modes/$1/* /data/nginx/default/ && nginx -t -q && nginx -s reload" \
    || fail "$1: nginx refused the rendered default site"
  sleep 1
}

# mode | expected status for / | body grep | redirect suffix
# 444 closes the connection, which curl reports as 000.
while IFS='|' read -r mode root_status root_body root_location; do
  use_mode "$mode"
  check "$mode: a token for an unknown host" unknown.test "/.well-known/acme-challenge/$TOKEN" 200 TOKEN-BODY
  check "$mode: a missing token" unknown.test /.well-known/acme-challenge/missing 404
  check "$mode: / keeps the mode's answer" unknown.test / "$root_status" "$root_body" "$root_location"
done <<'EOF'
none|404||
not_found|404||
no_response|000||
redirect|301||elsewhere.test/
congratulations|200|MegooPM|
custom_page|200|CUSTOM-PAGE|
EOF

echo "PASS acme-challenge"
```

### Code D: additions to `bouncer-phase.sh`, section 7 (client banned)

```bash
# The ACME challenge path is never checked over plain HTTP: a banned client
# (Let's Encrypt's validators share IPs with the world) still gets the token
# on the default server, and still reaches each probe server's own answer.
expect "ban, default server ACME token" 200 "$(status 80 /.well-known/acme-challenge/probe-token)"
expect "ban, access reference ACME path"      200 "$(status 8001 /.well-known/acme-challenge/x)"
expect "ban, server-level return ACME path"   302 "$(status 8002 /.well-known/acme-challenge/x)"
expect "ban, location-level return ACME path" 404 "$(status 8003 /.well-known/acme-challenge/x)"
expect "ban, server-rewrite / still refused"  403 "$(status 80 /)"
```

### Code E: `backend/tests/test_compose_acme.py`

```python
"""The staging directory the certificate dialog's test runs against.

Read as text, like the other compose tests, so this runs wherever the repo is
checked out. The line sits in each file's shared env anchor, so the backend
and the worker both get it.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from app.core.config import Settings

REPO_ROOT = Path(__file__).resolve().parents[2]
STAGING = "https://acme-staging-v02.api.letsencrypt.org/directory"


def test_the_staging_directory_defaults_to_lets_encrypt_staging() -> None:
    assert Settings().acme_staging_directory_url == STAGING


@pytest.mark.parametrize(
    "compose_file", ["docker-compose.yml", "docker-compose.dev.yml", "docker-compose.ha.yml"]
)
def test_every_compose_file_passes_the_staging_directory(compose_file: str) -> None:
    path = REPO_ROOT / compose_file
    if not path.exists():  # pragma: no cover - partial checkout
        pytest.skip(f"{compose_file} not present")
    line = f"ACME_STAGING_DIRECTORY_URL: ${{ACME_STAGING_DIRECTORY_URL:-{STAGING}}}"
    assert line in path.read_text(encoding="utf-8")
```

### Code F: builder tests (append to `test_certs_issuance.py`)

```python
# --- build_acme_issuer: the account key follows the directory -----------------------

from app.core.config import settings  # noqa: E402
from app.services.certs.issuance import build_acme_issuer  # noqa: E402


def test_build_acme_issuer_stores_the_account_key_under_its_directory(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "nginx_certs_dir", str(tmp_path))
    issuer = build_acme_issuer(
        directory_url="https://staging.test/directory",
        account_email="ops@example.com",
        challenge_type=ChallengeType.HTTP_01,
    )
    issuer._write_account_key("STAGING-KEY")

    assert issuer._directory_url == "https://staging.test/directory"
    assert issuer._account_email == "ops@example.com"
    assert issuer._read_account_key() == "STAGING-KEY"
    assert (
        storage.read_account_key(
            str(tmp_path), "https://staging.test/directory", settings.acme_account_email
        )
        == "STAGING-KEY"
    )
    assert (
        storage.read_account_key(
            str(tmp_path), settings.acme_directory_url, settings.acme_account_email
        )
        is None
    )


def test_build_acme_issuer_wires_propagation_only_for_dns01() -> None:
    dns = build_acme_issuer(
        directory_url="https://staging.test/directory",
        account_email=None,
        challenge_type=ChallengeType.DNS_01,
    )
    http = build_acme_issuer(
        directory_url="https://staging.test/directory",
        account_email=None,
        challenge_type=ChallengeType.HTTP_01,
    )
    assert dns._propagation_check is not None
    assert http._propagation_check is None


def test_build_issuer_keys_the_account_by_the_meta_directory(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "nginx_certs_dir", str(tmp_path))
    cert = _pending_cert()
    cert.meta = {"challenge": "http-01", "directory_url": "https://other.test/directory"}

    issuer = build_issuer(cert)
    issuer._write_account_key("OTHER-KEY")

    assert issuer._directory_url == "https://other.test/directory"
    assert (
        storage.read_account_key(
            str(tmp_path), "https://other.test/directory", settings.acme_account_email
        )
        == "OTHER-KEY"
    )
```

### Code G: `issuance.py`, the builder

```python
def build_acme_issuer(
    *,
    directory_url: str,
    account_email: str | None,
    challenge_type: str,
    dns_provider: DnsProvider | None = None,
) -> AcmeIssuer:
    """An :class:`AcmeIssuer` on ``directory_url``. Real issuance and the staging test share it.

    The account key is read and written under ``directory_url``, the directory
    actually used, so staging and production each keep their own account.
    DNS-01 issuers also confirm the TXT record is visible before answering, by
    the route ``acme_dns_propagation_mode`` selects.
    """
    propagation_check = None
    if challenge_type == ChallengeType.DNS_01:
        propagation_check = functools.partial(
            check_propagation,
            mode=settings.acme_dns_propagation_mode,
            doh_urls=[url.strip() for url in settings.acme_doh_urls.split(",") if url.strip()],
            timeout_seconds=settings.acme_dns_propagation_timeout_seconds,
            interval_seconds=settings.acme_dns_propagation_interval_seconds,
            settle_seconds=settings.acme_dns_propagation_settle_seconds,
        )
    return AcmeIssuer(
        directory_url=directory_url,
        account_email=account_email,
        http_challenge_dir=settings.acme_http_challenge_dir,
        read_account_key=lambda: storage.read_account_key(
            settings.nginx_certs_dir, directory_url, settings.acme_account_email
        ),
        write_account_key=lambda pem: storage.write_account_key(
            settings.nginx_certs_dir, directory_url, settings.acme_account_email, pem
        ),
        challenge_type=challenge_type,
        dns_provider=dns_provider,
        propagation_check=propagation_check,
    )


def build_issuer(
    certificate: Certificate,
    *,
    dns_provider: DnsProvider | None = None,
) -> CertIssuer:
    """(keep the current docstring, and add: the ACME path goes through :func:`build_acme_issuer`.)"""
    if certificate.provider == CertificateProvider.self_signed or settings.acme_self_signed:
        return SelfSignedIssuer()

    meta = certificate.meta or {}
    return build_acme_issuer(
        directory_url=meta.get("directory_url") or settings.acme_directory_url,
        account_email=meta.get("account_email") or settings.acme_account_email,
        challenge_type=meta.get("challenge", ChallengeType.HTTP_01),
        dns_provider=dns_provider,
    )
```

### Code H: issuer tests (append to `test_certs_issuance.py`)

```python
# --- what Let's Encrypt said, and HTTP-01 token cleanup -------------------------------

from types import SimpleNamespace  # noqa: E402

from app.services.certs.acme_client import AcmeIssuanceError  # noqa: E402


def _failed_authzr(domain: str, detail: str):
    from acme import challenges, messages

    challb = messages.ChallengeBody(
        chall=challenges.HTTP01(token=b"t" * 32),
        status=messages.STATUS_INVALID,
        error=messages.Error(typ="urn:ietf:params:acme:error:unauthorized", detail=detail),
    )
    body = messages.Authorization(
        identifier=messages.Identifier(typ=messages.IDENTIFIER_FQDN, value=domain),
        challenges=[challb],
        status=messages.STATUS_INVALID,
    )
    return messages.AuthorizationResource(body=body, uri=f"https://acme.test/authz/{domain}")


class _HttpChallb:
    def __init__(self, seed: bytes) -> None:
        from acme import challenges

        self.chall = challenges.HTTP01(token=seed * 32)

    def response_and_validation(self, account_jwk):
        return self.chall.response_and_validation(account_jwk)


class _FakeAcmeClient:
    """Order with one authorization per domain; records the token files seen at answer time."""

    def __init__(self, domains: list[str], finalize) -> None:
        self.order = SimpleNamespace(
            authorizations=[
                SimpleNamespace(
                    body=SimpleNamespace(
                        identifier=SimpleNamespace(value=d),
                        challenges=[_HttpChallb(bytes([65 + i]))],
                    )
                )
                for i, d in enumerate(domains)
            ]
        )
        self._finalize = finalize
        self.seen: list[str] = []

    def new_order(self, csr_pem):
        return self.order

    def answer_challenge(self, challb, response):
        self.seen.append(challb.chall.encode("token"))

    def poll_and_finalize(self, order):
        return self._finalize()


def _http_issuer(tmp_path, monkeypatch, fake: _FakeAcmeClient) -> AcmeIssuer:
    issuer = AcmeIssuer(
        directory_url="https://acme.test/directory",
        account_email=None,
        http_challenge_dir=str(tmp_path),
        read_account_key=lambda: None,
        write_account_key=lambda pem: None,
    )
    monkeypatch.setattr(issuer, "_new_client", lambda jwk: fake)
    return issuer


def test_a_failed_validation_reads_lets_encrypts_detail_per_domain(tmp_path, monkeypatch) -> None:
    from acme import errors

    def refuse():
        raise errors.ValidationError(
            [
                _failed_authzr("app.example.com", "203.0.113.10: Invalid response from http://app.example.com/x: 404"),
                _failed_authzr("www.example.com", "DNS problem: NXDOMAIN looking up A for www.example.com"),
            ]
        )

    fake = _FakeAcmeClient(["app.example.com", "www.example.com"], refuse)
    with pytest.raises(AcmeIssuanceError) as caught:
        _http_issuer(tmp_path, monkeypatch, fake).issue(["app.example.com", "www.example.com"])

    assert str(caught.value).splitlines() == [
        "app.example.com: 203.0.113.10: Invalid response from http://app.example.com/x: 404",
        "www.example.com: DNS problem: NXDOMAIN looking up A for www.example.com",
    ]


def test_an_error_without_text_is_named_by_its_class(tmp_path, monkeypatch) -> None:
    class Silent(Exception):
        pass

    def silent():
        raise Silent()

    fake = _FakeAcmeClient(["app.example.com"], silent)
    with pytest.raises(AcmeIssuanceError, match="^Silent$"):
        _http_issuer(tmp_path, monkeypatch, fake).issue(["app.example.com"])


def test_http01_tokens_are_removed_after_success(tmp_path, monkeypatch) -> None:
    pem = SelfSignedIssuer().issue(["app.example.com"]).fullchain_pem
    fake = _FakeAcmeClient(["app.example.com"], lambda: SimpleNamespace(fullchain_pem=pem))

    _http_issuer(tmp_path, monkeypatch, fake).issue(["app.example.com"])

    assert len(fake.seen) == 1  # the token existed while the challenge was answered
    assert list(tmp_path.iterdir()) == []


def test_http01_tokens_are_removed_after_failure(tmp_path, monkeypatch) -> None:
    def boom():
        raise RuntimeError("order failed")

    fake = _FakeAcmeClient(["app.example.com", "www.example.com"], boom)
    with pytest.raises(RuntimeError, match="order failed"):
        _http_issuer(tmp_path, monkeypatch, fake).issue(["app.example.com", "www.example.com"])

    assert len(fake.seen) == 2
    assert list(tmp_path.iterdir()) == []
```

Lines longer than 100 characters must be wrapped to pass `ruff format`.

To prove the token existed at answer time, `answer_challenge` can also assert `(tmp_path / token).is_file()`. Add `self.dir = tmp_path` to the fake if you do that.

### Code I: `acme_client.py` changes

```python
class AcmeIssuanceError(RuntimeError):
    """An ACME issuance failed. The text is what the CA said, one line per domain."""


def _describe_failed_authorizations(failed_authzrs) -> str:
    """``<domain>: <detail>`` for every failed challenge Let's Encrypt reported.

    acme's ``ValidationError`` carries the failed authorizations but no text, so
    without this a failed challenge was recorded as an empty ``last_error``.
    """
    lines: list[str] = []
    for authzr in failed_authzrs:
        domain = authzr.body.identifier.value
        details = [
            challb.error.detail or challb.error.description or challb.error.typ
            for challb in authzr.body.challenges
            if challb.error is not None
        ]
        if not details:
            status = getattr(authzr.body.status, "name", authzr.body.status)
            details = [f"authorization {status}"]
        lines.extend(f"{domain}: {detail}" for detail in details)
    return "\n".join(lines) or "Let's Encrypt refused the authorizations"


class AcmeIssuer:
    ...
    def issue(self, domain_names: list[str]) -> IssuedCertificate:
        """Issue over ACME. Failures carry the CA's own words (see AcmeIssuanceError)."""
        from acme import errors

        try:
            return self._issue(domain_names)
        except errors.ValidationError as exc:
            raise AcmeIssuanceError(_describe_failed_authorizations(exc.failed_authzrs)) from exc
        except AcmeIssuanceError:
            raise
        except Exception as exc:
            if str(exc):
                raise
            raise AcmeIssuanceError(type(exc).__name__) from exc

    def _issue(self, domain_names: list[str]) -> IssuedCertificate:
        # the current body of issue(), unchanged
        ...

    def _provision_challenge(self, challb, domain: str, validation: str, cleanups: list) -> None:
        if self._challenge_type == ChallengeType.HTTP_01:
            token = challb.chall.encode("token")
            path = Path(self._http_challenge_dir)
            path.mkdir(parents=True, exist_ok=True)
            token_path = path / token
            token_path.write_text(validation)
            cleanups.append((str(token_path), validation))
        else:
            ...  # unchanged DNS-01 branch

    def _cleanup_challenges(self, cleanups: list) -> None:
        if self._challenge_type == ChallengeType.HTTP_01:
            # Tokens are single-use. Left behind, they pile up with every run.
            for token_path, _ in cleanups:
                try:
                    Path(token_path).unlink(missing_ok=True)
                except OSError:  # cleanup must not mask the issuance result
                    pass
            return
        if self._dns_provider:
            ...  # unchanged DNS-01 loop
```

### Code J: `backend/tests/test_certs_staging_test.py`

```python
"""The staging test task: one issuance on Let's Encrypt staging, discarded.

The issuer is injected (no network) and the session factory is the in-memory
SQLite one from conftest, the pattern of test_certs_issuance.py.
"""

from __future__ import annotations

import pytest
from app.core.config import settings
from app.services import tasks as task_service
from app.services.certs import dns_credentials
from app.services.certs.acme_client import (
    AcmeIssuanceError,
    DnsProviderNotConfigured,
    SelfSignedIssuer,
)
from app.tasks import certs as cert_tasks


class _RefusingIssuer:
    def issue(self, domain_names):
        raise AcmeIssuanceError("app.example.com: 203.0.113.10: Invalid response: 404")


async def test_a_passing_test_reports_ok_and_writes_nothing(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings, "nginx_certs_dir", str(tmp_path))
    result = await cert_tasks._test_issue_async(
        ["app.example.com"], "http-01", None, None, issuer=SelfSignedIssuer()
    )
    assert result == {
        "ok": True,
        "simulated": False,
        "challenge": "http-01",
        "domain_names": ["app.example.com"],
        "error": None,
    }
    assert list(tmp_path.iterdir()) == []


async def test_a_failing_test_reports_lets_encrypts_message() -> None:
    result = await cert_tasks._test_issue_async(
        ["app.example.com"], "http-01", None, None, issuer=_RefusingIssuer()
    )
    assert result["ok"] is False
    assert result["error"] == "app.example.com: 203.0.113.10: Invalid response: 404"


async def test_self_signed_mode_simulates_without_contacting_anyone(monkeypatch) -> None:
    monkeypatch.setattr(settings, "acme_self_signed", True)
    result = await cert_tasks._test_issue_async(["app.example.com"], "dns-01", None, 7)
    assert result["ok"] is True
    assert result["simulated"] is True
    assert result["challenge"] == "dns-01"


async def test_a_dns01_test_with_a_missing_credential_fails_cleanly(session_factory) -> None:
    result = await cert_tasks._test_issue_async(
        ["*.example.com"], "dns-01", None, 999, session_factory=session_factory
    )
    assert result["ok"] is False
    assert "999 no longer exists" in result["error"]


async def test_the_staging_directory_is_the_one_used(monkeypatch) -> None:
    seen: dict = {}

    def fake_builder(**kwargs):
        seen.update(kwargs)
        return SelfSignedIssuer()

    monkeypatch.setattr(cert_tasks, "build_acme_issuer", fake_builder)
    monkeypatch.setattr(settings, "acme_staging_directory_url", "https://staging.test/dir")
    result = await cert_tasks._test_issue_async(["app.example.com"], "http-01", "me@x.test", None)
    assert result["ok"] is True
    assert seen == {
        "directory_url": "https://staging.test/dir",
        "account_email": "me@x.test",
        "challenge_type": "http-01",
        "dns_provider": None,
    }


async def test_build_provider_by_id_refuses_none_and_unknown(session_factory) -> None:
    async with session_factory() as session:
        with pytest.raises(DnsProviderNotConfigured):
            await dns_credentials.build_provider_by_id(session, None)
        with pytest.raises(DnsProviderNotConfigured, match="no longer exists"):
            await dns_credentials.build_provider_by_id(session, 999)


def test_enqueue_runs_the_task_and_its_result_is_readable(monkeypatch) -> None:
    # Celery runs eagerly in tests (conftest); self-signed mode keeps it offline.
    monkeypatch.setattr(settings, "acme_self_signed", True)
    enqueued = task_service.enqueue_cert_test(
        domain_names=["app.example.com"],
        challenge="http-01",
        account_email=None,
        dns_credential_id=None,
    )
    status = task_service.get_task_status(enqueued.task_id)
    assert status.ready is True
    assert status.result["simulated"] is True
```

### Code K: `dns_credentials.py`, `tasks/certs.py`, `services/tasks.py`

```python
# dns_credentials.py
async def build_provider_by_id(db: AsyncSession, credential_id: int | None) -> LexiconDnsProvider:
    """Resolve a saved DNS credential id into a ready provider."""
    if credential_id is None:
        raise DnsProviderNotConfigured("Choose DNS provider credentials for the DNS-01 challenge.")
    credential = await get_credential(db, int(credential_id))
    if credential is None:
        raise DnsProviderNotConfigured(f"DNS credential {credential_id} no longer exists")
    return build_provider(credential)


async def build_provider_for(db: AsyncSession, certificate: Certificate) -> LexiconDnsProvider:
    """Resolve ``certificate.meta['dns_credential_id']`` into a ready provider."""
    credential_id = (certificate.meta or {}).get("dns_credential_id")
    if credential_id is None:
        raise DnsProviderNotConfigured(
            "Certificate has no DNS credential; choose one for the DNS-01 challenge."
        )
    return await build_provider_by_id(db, credential_id)
```

```python
# tasks/certs.py: new imports
from app.services.certs.acme_client import CertIssuer, ChallengeType
from app.services.certs.issuance import build_acme_issuer, build_issuer, issue_for_certificate


async def _test_issue_async(
    domain_names: list[str],
    challenge: str,
    account_email: str | None,
    dns_credential_id: int | None,
    *,
    session_factory: async_sessionmaker | None = None,
    issuer: CertIssuer | None = None,
) -> dict:
    """Run one issuance on Let's Encrypt staging and discard the certificate.

    Never raises: the outcome is the return value, so the dialog reads one
    shape. No certificate row, no file under the certs folder, no reload, no
    event. ``session_factory`` and ``issuer`` are injectable for tests, like
    ``_issue_async``. The database is opened only for DNS-01, to load the
    credential: no secret travels in the task arguments.
    """
    result = {
        "ok": False,
        "simulated": False,
        "challenge": challenge,
        "domain_names": list(domain_names),
        "error": None,
    }
    if settings.acme_self_signed:
        return {**result, "ok": True, "simulated": True}
    engine = None
    try:
        if issuer is None:
            dns_provider = None
            if challenge == ChallengeType.DNS_01:
                if session_factory is None:
                    engine = create_async_engine(settings.database_url, poolclass=NullPool)
                    session_factory = async_sessionmaker(engine, expire_on_commit=False)
                async with session_factory() as session:
                    dns_provider = await dns_credentials.build_provider_by_id(
                        session, dns_credential_id
                    )
            issuer = build_acme_issuer(
                directory_url=settings.acme_staging_directory_url,
                account_email=account_email or settings.acme_account_email,
                challenge_type=challenge,
                dns_provider=dns_provider,
            )
        issuer.issue(list(domain_names))
    except Exception as exc:  # noqa: BLE001 - a failed test is a result, not a task failure
        return {**result, "error": str(exc) or type(exc).__name__}
    finally:
        if engine is not None:
            await engine.dispose()
    return {**result, "ok": True}


@celery_app.task(name="app.tasks.certs.test_issue")
def test_issue(
    domain_names: list[str],
    challenge: str,
    account_email: str | None = None,
    dns_credential_id: int | None = None,
) -> dict:
    """The new-certificate dialog's "Test (staging)": issue on staging, keep nothing."""
    return asyncio.run(
        _test_issue_async(domain_names, challenge, account_email, dns_credential_id)
    )
```

```python
# services/tasks.py
from app.tasks.certs import issue_certificate, renew_certificate, test_issue


def enqueue_cert_test(
    *,
    domain_names: list[str],
    challenge: str,
    account_email: str | None,
    dns_credential_id: int | None,
) -> TaskEnqueued:
    """Enqueue a Let's Encrypt staging test run and return its handle."""
    async_result = test_issue.delay(domain_names, challenge, account_email, dns_credential_id)
    return TaskEnqueued(task_id=async_result.id, status=async_result.status)
```

### Code L: route tests (append to `test_certs_api.py`)

```python
# --- POST /letsencrypt/test: staging run, no certificate row ------------------------

import pytest  # noqa: E402
from app.models.audit_log import AuditLog  # noqa: E402
from app.schemas.tasks import TaskEnqueued  # noqa: E402
from app.services import tasks as task_service  # noqa: E402
from sqlalchemy import select  # noqa: E402

TEST = f"{BASE}/letsencrypt/test"


@pytest.fixture
def enqueued(monkeypatch) -> list[dict]:
    calls: list[dict] = []

    def fake(**kwargs):
        calls.append(kwargs)
        return TaskEnqueued(task_id="t-1", status="PENDING")

    monkeypatch.setattr(task_service, "enqueue_cert_test", fake)
    return calls


async def test_staging_test_requires_admin(db_client: AsyncClient, member_token: str, enqueued) -> None:
    resp = await db_client.post(
        TEST, headers={"Authorization": f"Bearer {member_token}"},
        json={"name": "x", "domain_names": ["example.com"]},
    )
    assert resp.status_code == 403
    assert enqueued == []


async def test_staging_test_enqueues_and_audits_without_a_row(
    db_client: AsyncClient, admin_token: str, session_factory, enqueued
) -> None:
    # SQLite here has no `certificates` table: a 202 proves no row was written.
    resp = await db_client.post(
        TEST, headers={"Authorization": f"Bearer {admin_token}"},
        json={"name": "x", "domain_names": ["app.example.com"], "account_email": "ops@example.com"},
    )
    assert resp.status_code == 202, resp.text
    assert resp.json() == {"task_id": "t-1", "task_status": "PENDING"}
    assert enqueued == [{
        "domain_names": ["app.example.com"], "challenge": "http-01",
        "account_email": "ops@example.com", "dns_credential_id": None,
    }]
    async with session_factory() as session:
        rows = list((await session.execute(
            select(AuditLog).where(AuditLog.object_type == "certificate")
        )).scalars())
    assert len(rows) == 1
    assert rows[0].action == "update"
    assert rows[0].object_id is None
    assert rows[0].meta == {
        "action": "test_staging", "domain_names": ["app.example.com"],
        "challenge": "http-01", "dns_provider": None,
    }


@pytest.mark.parametrize(
    ("body", "detail"),
    [
        ({"domain_names": ["*.example.com"], "challenge": "dns-01"}, "dns_credential_id"),
        ({"domain_names": ["*.example.com"], "challenge": "dns-01", "dns_credential_id": 999999},
         "Unknown DNS credential"),
        ({"domain_names": ["example.com"], "dns_credential_id": 1}, "dns-01"),
    ],
)
async def test_staging_test_applies_the_dns01_credential_rules(
    db_client: AsyncClient, admin_token: str, enqueued, body: dict, detail: str
) -> None:
    resp = await db_client.post(
        TEST, headers={"Authorization": f"Bearer {admin_token}"}, json={"name": "w", **body}
    )
    assert resp.status_code == 422
    assert detail in resp.json()["detail"]
    assert enqueued == []
```

Run `ruff format` on the file afterwards. Move the new imports to the top of the module if you prefer; then the `# noqa: E402` comments are not needed.

### Code M: schema and routes

```python
# schemas/certificate.py
class CertificateTestEnqueued(BaseModel):
    """Response for a staging test: its tracking task. No certificate is created."""

    task_id: str
    task_status: str
```

```python
# api/routes/certificates.py
from sqlalchemy.ext.asyncio import AsyncSession
from app.schemas.certificate import (CertificateIssued, CertificateRead, CertificateTestEnqueued,
                                     CustomCertificateCreate, LetsEncryptCertificateCreate)


async def _dns_provider_of(db: AsyncSession, payload: LetsEncryptCertificateCreate) -> str | None:
    """Apply the DNS-01 credential rules; return the credential's provider (None for HTTP-01).

    DNS-01 requires saved DNS provider credentials (``dns_credential_id``);
    HTTP-01 must not carry one.
    """
    if payload.challenge == ChallengeType.DNS_01:
        if payload.dns_credential_id is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="DNS-01 requires dns_credential_id (saved DNS provider credentials)",
            )
        credential = await dns_credentials.get_credential(db, payload.dns_credential_id)
        if credential is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Unknown DNS credential"
            )
        return credential.provider
    if payload.dns_credential_id is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="dns_credential_id is only valid with the dns-01 challenge",
        )
    return None

# request_letsencrypt_certificate: replace its inline checks with
#     dns_provider = await _dns_provider_of(db, payload)


@router.post(
    "/letsencrypt/test",
    response_model=CertificateTestEnqueued,
    status_code=status.HTTP_202_ACCEPTED,
)
async def request_letsencrypt_staging_test(
    payload: LetsEncryptCertificateCreate, admin: AdminUser, db: SessionDep
) -> CertificateTestEnqueued:
    """Run the same request against Let's Encrypt staging. Admin-only.

    Same body and checks as ``POST /letsencrypt``, but no certificate row: the
    worker issues on staging and discards the result. Poll ``GET /tasks/{id}``
    for ``{ok, simulated, challenge, domain_names, error}``. Audited, because it
    creates real staging ACME orders.
    """
    dns_provider = await _dns_provider_of(db, payload)
    await audit_service.record_audit(
        db,
        actor=admin.email,
        action=AuditAction.update,
        object_type="certificate",
        meta={
            "action": "test_staging",
            "domain_names": payload.domain_names,
            "challenge": payload.challenge,
            "dns_provider": dns_provider,
        },
    )
    await db.commit()

    enqueued = task_service.enqueue_cert_test(
        domain_names=payload.domain_names,
        challenge=payload.challenge,
        account_email=payload.account_email,
        dns_credential_id=payload.dns_credential_id,
    )
    return CertificateTestEnqueued(task_id=enqueued.task_id, task_status=enqueued.status)
```

Docstring line: `* ``POST   /certificates/letsencrypt/test`` — run the same request on Let's Encrypt staging (nothing saved, returns a task id).`

### Code N: helper tests (append to `lib.test.ts`)

```ts
const base = { domains: ["app.example.com"], challenge: "http-01" as const, accountEmail: "", dnsCredentialId: "" };
const task = (over: Partial<TaskStatus>): TaskStatus => ({
  task_id: "t1", status: "SUCCESS", ready: true, result: null, error: null, ...over,
});

describe("stagingTestSignature", () => {
  it("ignores the name and a stale DNS credential under HTTP-01", () => {
    expect(stagingTestSignature(base)).toBe(stagingTestSignature({ ...base, dnsCredentialId: "4" }));
  });
  it("changes with the domains, challenge, email and DNS credential", () => {
    const s = stagingTestSignature(base);
    expect(stagingTestSignature({ ...base, domains: ["app.example.com", "www.example.com"] })).not.toBe(s);
    expect(stagingTestSignature({ ...base, accountEmail: "ops@example.com" })).not.toBe(s);
    const dns = { ...base, challenge: "dns-01" as const, dnsCredentialId: "1" };
    expect(stagingTestSignature(dns)).not.toBe(s);
    expect(stagingTestSignature({ ...dns, dnsCredentialId: "2" })).not.toBe(stagingTestSignature(dns));
  });
  it("ignores surrounding spaces in the email", () => {
    expect(stagingTestSignature({ ...base, accountEmail: " a@b.c " })).toBe(
      stagingTestSignature({ ...base, accountEmail: "a@b.c" }),
    );
  });
});

describe("stagingTestOutcome", () => {
  it("is running while the task is not ready", () => {
    expect(stagingTestOutcome(task({ ready: false, status: "PENDING" }))).toEqual({ kind: "running" });
  });
  it("passes with the domains", () => {
    const result = { ok: true, simulated: false, domain_names: ["app.example.com"], error: null };
    expect(stagingTestOutcome(task({ result }))).toEqual({ kind: "passed", domains: ["app.example.com"] });
  });
  it("is simulated in self-signed mode", () => {
    const result = { ok: true, simulated: true, domain_names: ["app.example.com"], error: null };
    expect(stagingTestOutcome(task({ result })).kind).toBe("simulated");
  });
  it("fails with one line per domain", () => {
    const result = { ok: false, simulated: false, domain_names: ["a.test", "b.test"], error: "a.test: 404\nb.test: NXDOMAIN" };
    expect(stagingTestOutcome(task({ result }))).toEqual({ kind: "failed", errors: ["a.test: 404", "b.test: NXDOMAIN"] });
  });
  it("fails with the task's error when the task itself crashed", () => {
    expect(stagingTestOutcome(task({ status: "FAILURE", error: "WorkerLostError" }))).toEqual({
      kind: "failed", errors: ["WorkerLostError"],
    });
  });
  it("never shows an empty failure", () => {
    const result = { ok: false, simulated: false, domain_names: [], error: "" };
    expect(stagingTestOutcome(task({ result }))).toEqual({
      kind: "failed", errors: ["Let's Encrypt staging refused the request."],
    });
  });
});
```

Add `import type { TaskStatus } from "@/lib/api";` to the imports.

### Code O: `lib.ts` helpers

```ts
import type { AcmeChallenge, Certificate, LetsEncryptCertificateCreate, TaskStatus } from "@/lib/api";

/**
 * What a staging test covers: domains, challenge, account email and (DNS-01
 * only) the credential. The name is not sent to Let's Encrypt, so renaming
 * keeps a result.
 */
export function stagingTestSignature(
  input: Pick<LetsEncryptFormInput, "domains" | "challenge" | "accountEmail" | "dnsCredentialId">,
): string {
  return JSON.stringify([
    input.domains,
    input.challenge,
    input.accountEmail.trim(),
    input.challenge === "dns-01" ? input.dnsCredentialId : "",
  ]);
}

export type StagingTestOutcome =
  | { kind: "passed"; domains: string[] }
  | { kind: "simulated"; domains: string[] }
  | { kind: "failed"; errors: string[] }
  | { kind: "running" };

/** The shape `app.tasks.certs.test_issue` returns. */
interface StagingTestResult {
  ok?: boolean;
  simulated?: boolean;
  domain_names?: string[];
  error?: string | null;
}

function errorLines(text: string | null | undefined, fallback: string): string[] {
  const lines = (text ?? "").split("\n").map((l) => l.trim()).filter(Boolean);
  return lines.length > 0 ? lines : [fallback];
}

/** Turn the polled task into what the dialog shows. */
export function stagingTestOutcome(status: TaskStatus): StagingTestOutcome {
  if (!status.ready) return { kind: "running" };
  if (status.status === "FAILURE" || status.error) {
    return { kind: "failed", errors: errorLines(status.error, "The test task failed.") };
  }
  const result = (status.result ?? {}) as StagingTestResult;
  const domains = result.domain_names ?? [];
  if (result.ok) return result.simulated ? { kind: "simulated", domains } : { kind: "passed", domains };
  return { kind: "failed", errors: errorLines(result.error, "Let's Encrypt staging refused the request.") };
}
```

### Code P: dialog tests (in `certificate-dialog.test.tsx`)

```tsx
import userEvent from "@testing-library/user-event";
import { certificates, dnsCredentials, tasks } from "@/lib/api";

async function fillHttp01(user: ReturnType<typeof userEvent.setup>) {
  await user.type(document.getElementById("le-name") as HTMLElement, "app");
  await user.type(document.getElementById("le-domains") as HTMLElement, "app.example.com{Enter}");
}
const done = (result: unknown) => ({ task_id: "t1", status: "SUCCESS", ready: true, result, error: null });

it("shows a passed staging test with its domains and saves nothing", async () => {
  const user = userEvent.setup();
  const test = vi.spyOn(certificates, "testLetsEncrypt").mockResolvedValue({ task_id: "t1", task_status: "PENDING" });
  const request = vi.spyOn(certificates, "requestLetsEncrypt");
  vi.spyOn(tasks, "get").mockResolvedValue(done({ ok: true, simulated: false, challenge: "http-01", domain_names: ["app.example.com"], error: null }));
  render(<CertificateDialog open onOpenChange={() => {}} onSaved={() => {}} />);
  await fillHttp01(user);
  await user.click(screen.getByRole("button", { name: "Test (staging)" }));
  expect(await screen.findByText("Staging test passed")).toBeInTheDocument();
  expect(screen.getByText(/app\.example\.com/)).toBeInTheDocument();
  expect(screen.getByText(/Nothing was saved/)).toBeInTheDocument();
  expect(test).toHaveBeenCalledWith({ name: "app", domain_names: ["app.example.com"], challenge: "http-01", account_email: null, dns_credential_id: null });
  expect(request).not.toHaveBeenCalled();
});

it("shows Let's Encrypt's message per domain when the test fails", async () => {
  // testLetsEncrypt resolved as above; tasks.get resolves done({ ok: false, ..., error:
  //   "app.example.com: 203.0.113.10: Invalid response: 404\nwww.example.com: DNS problem: NXDOMAIN" })
  // add both domains, click Test (staging)
  // expect findByText("Staging test failed"), then getByText for each of the two lines
});

it("disables the fields, Test and Request while a test runs, but not Cancel", async () => {
  // testLetsEncrypt: mockReturnValue(new Promise(() => {}))
  // after the click: getByRole("button", { name: "Testing…" }) is disabled,
  // "Request certificate" is disabled, #le-name is disabled, "Cancel" is enabled
});

it("hides the result once the domains no longer match what was tested", async () => {
  // a passed test as in the first test; then type "www.example.com{Enter}" in #le-domains
  // expect queryByText("Staging test passed") to be null
});

it("requests the certificate without a test", async () => {
  // requestLetsEncrypt: mockResolvedValue({ certificate: { name: "app" }, task_id: "t2", task_status: "PENDING" } as never)
  // onSaved = vi.fn(); fill; click "Request certificate"
  // await waitFor(() => expect(onSaved).toHaveBeenCalledWith({ taskId: "t2", label: "Issuing “app”" }))
  // expect testLetsEncrypt not called
});
```

The commented tests must be written out in full, the same way as the first one.

`pollTask` calls `tasks.get`. Spying on that object method works, while spying on an ESM re-export does not. A ready status on the first `get` means `pollTask` never waits.

If `#le-domains` is not the `<input>` element, read `components/domains/domain-tags-input.tsx` and use its input. `domain-tags-input.test.tsx` already types into it with `user.type(input, "Example.com{Enter}")`.

### Code Q: dialog changes (`certificate-dialog.tsx`)

```tsx
import { useEffect, useRef, useState } from "react";
import { ACME_CHALLENGES, certificates, dnsCredentials, pollTask, type AcmeChallenge, type DnsCredential } from "@/lib/api";
import {
  letsEncryptPayload, stagingTestOutcome, stagingTestSignature, type StagingTestOutcome,
} from "@/components/certificates/lib";

/** DNS-01 propagation alone can take 2 minutes; pollTask's default 2 minutes is too short. */
const STAGING_TEST_TIMEOUT_MS = 5 * 60_000;

// inside CertificateDialog, after the existing state:
const [testing, setTesting] = useState(false);
const [testResult, setTestResult] = useState<{ signature: string; outcome: StagingTestOutcome } | null>(null);
const testAbort = useRef<AbortController | null>(null);
// The dialog is mounted only while open: unmounting stops polling. The worker
// still finishes the staging order and discards it.
useEffect(() => () => testAbort.current?.abort(), []);

const busy = saving || testing;
const signature = stagingTestSignature({ domains: leDomains, challenge, accountEmail, dnsCredentialId });
// Derived, not cleared by an effect: a result is shown only for the form it tested.
const shownTest = testResult && testResult.signature === signature ? testResult.outcome : null;

function validLetsEncrypt() {
  setError(null);
  if (leDomainsInvalid) {
    setError("Fix the highlighted domain first.");
    return null;
  }
  const result = letsEncryptPayload({ name: leName, domains: leDomains, challenge, accountEmail, dnsCredentialId });
  if (!result.ok) {
    setError(result.error);
    return null;
  }
  return result.body;
}

async function submitLetsEncrypt() {
  const body = validLetsEncrypt();
  if (!body) return;
  setSaving(true);
  // … the existing try/catch/finally, posting `body` …
}

async function testLetsEncrypt() {
  const body = validLetsEncrypt();
  if (!body) return;
  const tested = signature;
  const controller = new AbortController();
  testAbort.current = controller;
  setTestResult(null);
  setTesting(true);
  try {
    const enqueued = await certificates.testLetsEncrypt(body);
    const status = await pollTask(enqueued.task_id, { timeoutMs: STAGING_TEST_TIMEOUT_MS, signal: controller.signal });
    setTestResult({ signature: tested, outcome: stagingTestOutcome(status) });
  } catch (err) {
    if ((err as { name?: string }).name !== "AbortError") setError(describeError(err).message);
  } finally {
    setTesting(false);
  }
}
```

The JSX in the Let's Encrypt panel:
- Every field there (`le-name`, `DomainTagsInput`, the challenge `SelectTrigger`, `le-email`, the DNS `SearchableSelect`) uses `disabled={busy}`. The DNS picker keeps `|| dnsOptions.length === 0`.
- `{shownTest ? <StagingTestResultBox outcome={shownTest} /> : null}` goes directly above the existing `{error ? … : null}` line.
- The footer:

```tsx
<DialogFooter>
  <Button variant="outline" onClick={() => onOpenChange(false)} disabled={saving}>Cancel</Button>
  <Button variant="outline" onClick={testLetsEncrypt} disabled={busy}>
    {testing ? "Testing…" : "Test (staging)"}
  </Button>
  <Button onClick={submitLetsEncrypt} disabled={busy}>
    {saving ? "Requesting…" : "Request certificate"}
  </Button>
</DialogFooter>
```

The result box, in the same file:

```tsx
/** Let's Encrypt staging's verdict, shown above the buttons. */
function StagingTestResultBox({ outcome }: { outcome: StagingTestOutcome }) {
  if (outcome.kind === "passed") {
    return (
      <div role="status" className="rounded-md border border-success/30 bg-success/5 p-3 text-sm">
        <p className="font-medium text-success">Staging test passed</p>
        <p className="text-muted-foreground">
          Let&apos;s Encrypt staging issued a certificate for {outcome.domains.join(", ")}. Nothing was saved.
        </p>
      </div>
    );
  }
  if (outcome.kind === "failed") {
    return (
      <div role="status" className="rounded-md border border-destructive/30 bg-destructive/5 p-3 text-sm">
        <p className="font-medium text-destructive">Staging test failed</p>
        <ul className="mt-1 space-y-1">
          {outcome.errors.map((line) => (
            <li key={line} className="font-mono text-xs break-words">{line}</li>
          ))}
        </ul>
      </div>
    );
  }
  const [title, detail] =
    outcome.kind === "simulated"
      ? ["Simulated test", "ACME_SELF_SIGNED is on, so Let's Encrypt was not contacted. Nothing was saved."]
      : ["Test still running", "Let's Encrypt staging has not answered after 5 minutes. You can still request the certificate."];
  return (
    <div role="status" className="rounded-md border bg-muted/40 p-3 text-sm">
      <p className="font-medium">{title}</p>
      <p className="text-muted-foreground">{detail}</p>
    </div>
  );
}
```

The texts follow the approved mockup's states (passed, failed, simulated, still running). Keep the headings exactly as written: the tests look for "Staging test passed" and "Staging test failed".
