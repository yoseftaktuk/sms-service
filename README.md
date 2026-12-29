# sms-service

FastAPI service that receives a Nedarim Plus transaction webhook and sends the donation receipt link by SMS (Yemot), then WhatsApp (GreenAPI) if SMS fails. When Shlink is configured, the message carries a short URL that redirects to the Ezcount receipt. Once an hour it also pulls new external incomes, such as cash, and sends the same message.

Endpoints:

- `POST /api/v1/webhooks/nedarim/transactions`
- `POST /api/v1/jobs/achnasot-sync`
- `POST /api/v1/jobs/gate-forward-retry`

## Environment file

Copy the example and fill in the secrets locally. Do not commit `.env`.

```bash
cp .env.example .env
```

### Required

| Variable | What to put |
| --- | --- |
| `DATABASE_URL` | Postgres URL for the app, for example `postgresql+asyncpg://postgres:postgres@localhost:5432/sms_service` |
| `NEDARIM_WEBHOOK_SECRET` | HMAC secret from Nedarim (Webhook settings). The endpoint returns 503 until this is set. |
| `SYNC_JOB_TOKEN` | Shared secret for the hourly external-income sync. `POST /api/v1/jobs/achnasot-sync` returns 503 until this is set. |
| `NEDARIM_API_PASSWORD` | Nedarim API password (`npk_...`). Used by `ShowInvoice`, and by the hourly external-income pull. |
| `YEMOT_API_KEY` | Yemot firewall API key. Sent as the `Authorization` header for `SendSms`. |
| `GREENAPI_ID_INSTANCE` | GreenAPI instance id. Used only when SMS fails. |
| `GREENAPI_API_TOKEN` | GreenAPI API token. Used only when SMS fails. |

### Optional

| Variable | Default | What to put |
| --- | --- | --- |
| `NEDARIM_MOSAD_ID` | `7018669` | Institution id. A webhook with a different `MosadNumber` is rejected. |
| `NEDARIM_HMAC_MAX_SKEW_SECONDS` | `300` | How far `X-Nedarim-Timestamp` may be from the current time. |
| `YEMOT_SMS_FROM` | empty | Approved sender id. Leave empty to use Yemot's default. |
| `YEMOT_API_BASE_URL` | `https://www.call2all.co.il/ym/api` | Yemot API base URL. |
| `GREENAPI_API_URL` | `https://api.green-api.com` | GreenAPI base URL. |
| `ENVIRONMENT` | `development` | `development` or `production`. |
| `TEST_DATABASE_URL` | `postgresql+asyncpg://postgres:postgres@localhost:5432/sms_service_test` | Postgres URL used only by pytest. |
| `SHLINK_BASE_URL` | empty | Shlink origin reachable from this service, for example `https://s.example.com` or an internal URL. Empty skips shortening and sends the Ezcount URL. |
| `SHLINK_API_KEY` | empty | Shlink API key. The same value as `INITIAL_API_KEY` on the first Shlink boot. Empty skips shortening. |
| `MIKVEH_GATE_WEBHOOK_URL` | empty | Mikveh gate webhook, for example `https://poaleyzedek.net/api/payments/nedarim/webhook`. Empty keeps matching subscriptions queued without sending them. |

`postgres://` and `postgresql://` URLs are rewritten to `postgresql+asyncpg://` automatically.

## Short links

Shlink runs as its own container (`shlinkio/shlink:stable`). It is not part of this process. It answers `GET /{code}` with a redirect to the Ezcount receipt. This service only calls `POST /rest/v3/short-urls`.

The website keeps the apex domain and `www`. Add one DNS record, `s.example.com`, as an A or CNAME to the Shlink host. Do not set website cookies with `Domain=.example.com`, or browsers will send them to the short domain.

Shlink listens on port 8080 over HTTP. Put a TLS reverse proxy in front of it for `s.example.com` only, forwarding to `127.0.0.1:8080`. Set `DEFAULT_DOMAIN=s.example.com` and `IS_HTTPS_ENABLED=true` so the SMS link is `https://s.example.com/{code}`.

Persist the SQLite database on a private volume mounted at `/etc/shlink/data`. That file holds every receipt URL. Do not publish the volume or its backups.

```bash
docker run --name shlink \
  -p 127.0.0.1:8080:8080 \
  -v shlink-data:/etc/shlink/data \
  -e DEFAULT_DOMAIN=s.example.com \
  -e IS_HTTPS_ENABLED=true \
  -e INITIAL_API_KEY='replace-with-a-long-random-value' \
  -e AUTO_RESOLVE_TITLES=false \
  -e DISABLE_TRACKING=true \
  -e DEFAULT_SHORT_CODES_LENGTH=10 \
  -e SHORT_URL_MODE=strict \
  shlinkio/shlink:stable
```

`INITIAL_API_KEY` is stored as a hash. Copy it into `SHLINK_API_KEY` before you remove it. After the first successful boot, delete `INITIAL_API_KEY` from the container environment and start the container again. The hashed key in the volume stays valid. If the image refuses to start without `GEOLITE_LICENSE_KEY`, set a free MaxMind key. Tracking is disabled, so visits are not stored.

`SHLINK_BASE_URL` is the origin this service can call. Use `https://s.example.com` when the API is public, or an internal URL when it is not. The link placed in the SMS is the `shortUrl` field from Shlink, built from `DEFAULT_DOMAIN`, not from `SHLINK_BASE_URL`.

On the proxy, rate-limit requests for unknown codes. Leave `GET /{code}` and `GET /rest/health` public. Block the rest of `/rest` from the internet when sms-service can reach Shlink on a private network. Define the limit zone in the proxy's `http` block, not inside the server:

```nginx
limit_req_zone $binary_remote_addr zone=shlink:10m rate=10r/s;

server {
    listen 443 ssl;
    server_name s.example.com;

    location = /rest/health {
        proxy_pass http://127.0.0.1:8080;
    }

    location /rest/ {
        allow 10.0.0.0/8;
        deny all;
        proxy_pass http://127.0.0.1:8080;
    }

    location / {
        limit_req zone=shlink burst=20 nodelay;
        proxy_pass http://127.0.0.1:8080;
    }
}
```

If sms-service must call the public origin, drop the `allow`/`deny` lines and rely on a long random API key.

Only `https://files.ezcount.co.il/...` receipts are shortened. Any other URL is sent unchanged. A failed Shlink call also sends the original Ezcount URL, and the donation is still delivered.

Check the instance with `GET https://s.example.com/rest/health`. The body is JSON with `"status": "pass"`. Then shorten one receipt and open the short link. It should redirect to the Ezcount document.

## External incomes

Cash and other manual receipts do not arrive on the transaction webhook. Cloud Scheduler calls `POST /api/v1/jobs/achnasot-sync` at minute 0 of every hour in `Asia/Jerusalem`.

Send `Authorization: Bearer $SYNC_JOB_TOKEN`. The first successful call only stores the highest external-income id and does not send messages. Later calls ask Nedarim for ids above that mark (`GetAchnasotJson`, `Order=Asc`, pages of 20). If more than 20 new incomes arrived, the run continues from the updated cursor until the backlog is cleared (up to 10 pages). Each income is stored by its id. A donor is texted once, with the same receipt sentence as a webhook donation, after `ShowInvoice` returns a link. A row already marked `sent` (or skipped) is not texted again.

An income with no receipt yet stays pending. Later hours call `ShowInvoice` until a link appears or 30 days pass. No phone number skips the send. A failed send is retried on a later hour.

`GetAchnasotJson` allows 20 calls per hour for this institution and source IP. One hourly run stays inside that limit.

Create the schedule once. Replace the service URL, and use the same value stored on Cloud Run as `SYNC_JOB_TOKEN`:

```bash
gcloud scheduler jobs create http achnasot-sync \
  --location=me-west1 \
  --schedule="0 * * * *" \
  --time-zone="Asia/Jerusalem" \
  --uri="https://SERVICE_URL/api/v1/jobs/achnasot-sync" \
  --http-method=POST \
  --headers="Authorization=Bearer SYNC_JOB_TOKEN" \
  --attempt-deadline=300s
```

Cloud Build does not create this job.


## Mikveh gate

A Nedarim webhook whose `Groupe` is exactly `מנוי מקווה חודש` or `ערך צבור למקווה` is saved and then posted to the gate. Other categories are not forwarded. The match is exact: no trimming and no partial match. The body is the original JSON, byte for byte, including extra fields. The payment still gets the same receipt SMS.

Nedarim sends each webhook only once, so the forward is stored before the 200 reply. The gate call runs afterwards and never changes that reply. `processed`, `duplicate`, `user_unresolved` and `ignored_category` are final. A timeout, network error, `429` or `5xx` is retried later, at most once an hour. A `400`, `403` or unknown answer stays blocked until the job is called with `?release_blocked=true`. Logs include `TransactionId`, `Groupe`, the HTTP status and the gate code. `LastNum` is limited to the last 4 digits. The body and `Zeout` are not logged.

The gate accepts this webhook only from an allowlisted public IP. Cloud Run needs a fixed outbound address before `MIKVEH_GATE_WEBHOOK_URL` is set. Create a static address and Cloud NAT in `me-west1`, route all Cloud Run egress through the VPC, and add that address to `NEDARIM_WEBHOOK_ALLOWED_IPS` on the gate. If the temporary gate address is ngrok, the forward adds `ngrok-skip-browser-warning: true`. Do not send `CF-Connecting-IP` or `X-Real-IP`.

Create the retry job once. It uses the same token as `achnasot-sync`:

```bash
gcloud scheduler jobs create http gate-forward-retry \
  --location=me-west1 \
  --schedule="*/5 * * * *" \
  --time-zone="Asia/Jerusalem" \
  --uri="https://SERVICE_URL/api/v1/jobs/gate-forward-retry" \
  --http-method=POST \
  --headers="Authorization=Bearer SYNC_JOB_TOKEN" \
  --attempt-deadline=300s
```

The table `gate_forwards` must exist before the new revision is deployed. Cloud Build does not run migrations:

```bash
alembic upgrade head
```

## Deploy

`cloudbuild.yaml` builds the image, pushes it to Artifact Registry, and deploys Cloud Run service `sms-service` in `me-west1`. A Cloud Build trigger on branch `main` runs that file on every push.

Set secrets on the Cloud Run service once, using the names in `.env.example`. The build file does not set or replace them.
