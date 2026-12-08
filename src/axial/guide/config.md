# axial.yaml

```yaml
version: 2                     # config format version
engine: ">=0.1,<0.2"           # axial versions this project works with
bigquery:
  billing_project: my-project  # runs and pays for queries
  location: EU                 # job location; must match the data
  datasets: [my-project.analytics]   # where agents look first (axial tables)
  maximum_bytes_billed: 10737418240  # per job; larger jobs fail instead of billing
  wait_timeout_seconds: 90
billing: {mode: on_demand, price_per_tib_usd: 6.25}   # or mode: reservation
execution: {default_cache_ttl_seconds: 120, max_concurrent_jobs: 4, row_cap: 2000}
display: {title: null, locale: en-US, currency: USD, brand_color: null, logo: null, slow_tile_ms: 3000}
server: {port: 8765, trust_iap_user: false, iap_audience: null}   # see "Signed-in users"
storage: {backend: sqlite, path: .axial/history.sqlite3}   # or backend: postgres (below)
deploy: {service: null, region: null, project: null, viewers: [], record_viewers: false}
```

`deploy` is read by `axial deploy` only; see `axial guide deploy`.

These are all the keys. A key Axial does not know, in the file or from an `AXIAL_<SECTION>_<KEY>`
variable, is an error rather than being ignored, so a typo cannot silently leave a default
in place.

## Local DuckDB

Point a project at a DuckDB file instead of BigQuery. The `bigquery` and `billing`
sections are then ignored: nothing is billed, so there are no bytes, slots or costs.

```yaml
warehouse: duckdb              # bigquery (default) | duckdb
duckdb:
  path: ../warehouse/analytics.duckdb   # relative to the project root
  datasets: [analytics.main]   # schemas `axial tables` lists by default
  allow_external_access: false # true lets SQL read files and URLs (read_parquet, httpfs)
  threads: null                # optional DuckDB settings
  memory_limit: null           # e.g. "4GB"
```

The file is opened read-only, once per query, so a rebuilt database (written elsewhere and
moved into place) is picked up by the next query. External access is off by default and
cannot be switched back on from SQL.

## History storage

Execution history (Query usage, the Inspect drawer, `axial usage` and `axial bench`) is kept
in `.axial/history.sqlite3` by default. A hosted instance whose disk is wiped on restart,
such as Cloud Run, should keep it in PostgreSQL instead:

```yaml
storage:
  backend: postgres            # sqlite (default) | postgres
  pool_size: 4                 # connections per instance
  # url: set AXIAL_STORAGE_URL instead, so the password stays out of this file
```

`AXIAL_STORAGE_URL` takes a `postgresql://user:password@host:5432/dbname` URL or libpq
`key=value` pairs, used verbatim. Anything it leaves out comes from the standard `PGHOST`,
`PGPORT`, `PGUSER`, `PGPASSWORD` and `PGDATABASE` variables. Axial never prints the password;
messages name the database as `postgres user@host/dbname`.

From Cloud Run to Cloud SQL, attach the instance to the service and connect through its
unix socket, with the password from Secret Manager:

```sh
AXIAL_STORAGE_BACKEND=postgres
AXIAL_STORAGE_URL="host=/cloudsql/PROJECT:REGION:INSTANCE dbname=axial user=axial"
PGPASSWORD=...                 # mounted from a secret
```

Traffic to a remote host is encrypted and the server is verified by default: when the
connection string (or `PGSSLMODE`) does not set `sslmode`, a TCP host other than
`localhost`, `127.0.0.1` or `::1` gets `sslmode=verify-full`, and the operating system's
trust store (`sslrootcert=system`) unless `sslrootcert`, `PGSSLROOTCERT` or
`~/.postgresql/root.crt` names a CA. libpq's own default, `prefer`, falls back to plaintext
and accepts any certificate. A server with a private CA needs that CA:

```sh
AXIAL_STORAGE_URL="host=db.internal.example.com dbname=axial user=axial sslrootcert=/secrets/server-ca.pem"
```

When the server's certificate does not name the host you connect to (Cloud SQL's
per-instance certificates name the instance, not its IP address), add `sslmode=verify-ca`
with the same `sslrootcert`, or connect through the unix socket above. Unix sockets,
including Cloud SQL's `/cloudsql/...`, are left alone. Setting `sslmode` yourself always
wins; `sslmode=require` encrypts without checking who answers, so use it only on a network
you trust.

Axial creates its tables on first start and upgrades them on later ones; the database user
needs `CREATE` on the schema (the first of `search_path`, usually `public`). To keep the
tables apart, use a dedicated database, or `CREATE SCHEMA axial` and add
`options='-csearch_path=axial'` to the connection string. Several instances can share one
database: request and job IDs never collide, any instance may reconcile a job, and a late
update never reopens a finished one. The app cache stays per instance, so a new instance
runs a query once before serving it from its cache.

This needs the `postgres` extra: `pip install 'axial[postgres]'` or `uv tool install
'axial[postgres] @ git+https://github.com/lucasscariot/axial.git@main'`.

## Signed-in users

Behind Identity-Aware Proxy (IAP) every viewer runs queries as the same service account, so
BigQuery cannot tell who ran what. Turn on `trust_iap_user` to record each viewer instead:

```yaml
server:
  trust_iap_user: true         # or AXIAL_SERVER_TRUST_IAP_USER=true
  # the `aud` IAP signs for (or AXIAL_SERVER_IAP_AUDIENCE), one of:
  #   /projects/PROJECT_NUMBER/locations/REGION/services/SERVICE   IAP on Cloud Run
  #   /projects/PROJECT_NUMBER/global/backendServices/SERVICE_ID   load balancer
  #   /projects/PROJECT_NUMBER/apps/PROJECT_ID                     App Engine
  iap_audience: /projects/123456789/locations/europe-west2/services/ops-dashboards
```

`axial deploy` with `deploy.record_viewers: true` sets both for you.

Axial then verifies IAP's signed `X-Goog-IAP-JWT-Assertion` header on every request: an ES256
signature by one of Google's IAP keys (fetched from
`https://www.gstatic.com/iap/verify/public_key` and cached), the issuer
`https://cloud.google.com/iap`, the configured audience, and the expiry and issue times
(30 seconds of clock skew). It takes the email from the verified token, drops the namespace
before the colon, lowercases it and stores it on each request in history, including requests
served from the app cache or by another viewer's job. The unsigned
`X-Goog-Authenticated-User-Email` header is ignored.

It fails closed: with the setting on, a request without a valid assertion gets `401` and runs
nothing, whether it is a page or an API call. Only `/api/health` is exempt, for Cloud Run's
startup probe. So anyone who reaches the service without passing through IAP, for example
with a Cloud Run ID token and `run.invoker`, can neither claim an email nor use the
dashboards. The engine will not start with `trust_iap_user` on and no `iap_audience`.

Inspect shows the user, the runs of a query get a **User** column and Query usage adds a
**Users** table; a job counts for the user whose request started it. The email never goes
into BigQuery job IDs or labels. This is attribution, not access control: IAP decides who
gets in.

For local development only, `insecure_trust_unsigned_iap_header: true` (with no
`iap_audience`) reads the unsigned header instead, with no verification and no refusal: any
client can then claim any email. It is off by default and `axial serve` prints a warning
when it is on. Never set it on a deployed service. `axial up` always ignores
`trust_iap_user`, since any program on the machine can reach 127.0.0.1.

Emails are personal data. With the setting on, history holds who viewed which query and
when, for as long as you keep it: tell viewers, and apply your retention rules to the
history database. Axial does not write the email to its logs.

Override any value with `AXIAL_<SECTION>_<KEY>`, for example
`AXIAL_BIGQUERY_BILLING_PROJECT=other`. Values are parsed as YAML scalars.
