# Hosted deployment

Hosted mode is designed for one application process and a persistent local
disk. SQLite stores invite accounts, hashed sessions, claims and submissions;
images and dataset artifacts remain ordinary files. Local mode is unaffected.

## Accounts and invitations

Create a contributor invitation:

```sh
.venv/bin/python -m server.cli --create-invite alice
```

Add `--reviewer` for an account that can moderate submissions. Invitations are
one-use, expire after seven days, and are accepted by opening the generated
`/invite/...` path on the hosted site. Each invitation creates a new account, so
an invitation is refused for a name that already has an account.

### Signing in on more devices

Signed-in users open **Account → Link a device** to get a QR code and link that
sign another device in to the same account. A device link works once, expires
after ten minutes, and creating a new one replaces any unused link. The Account
dialog also lists signed-in devices and can sign out any of them.

Sessions expire after 90 days without use; using the site keeps them alive.
Logging out ends only that device's session. Claims belong to the account, so
they are released when its last device logs out.

If no device is signed in any more, create a login link for the existing
account:

```sh
.venv/bin/python -m server.cli --login-link alice
```

Revoke all of a contributor's sessions with:

```sh
.venv/bin/python -m server.cli --revoke-sessions alice
```

Before device links existed, signing in on another device required a second
invitation, which created a duplicate account with the same name. Fold such
duplicates into the oldest account, keeping reviewer access if any of them had
it, with:

```sh
.venv/bin/python -m server.cli --merge-users alice
```

## Anonymous usage counts

The hosted site counts, per UTC day, what visitors who aren't signed in do: how
often the home page is opened and its comparison link clicked, how often a guest
submits a photo, has it processed and downloads the result, and how often the
comparison is opened (from the home page or a shared link) and outlines are
added to it. Only those daily totals are
stored: no addresses, products or anything else about a visit. Signed-in
contributors and the deploy smoke check (`X-Smoke-Check` header) are not
counted. Page opens, clicks, submitted photos and added outlines are reported by the pages' scripts, so
visitors without JavaScript and most bots are not counted, and anyone could
inflate these numbers on purpose; treat them as a rough signal. Print the last 30 days
(or pass another number):

```sh
.venv/bin/python -m server.cli --usage
```

## Linux service and nginx

Clone the application outside `/home`, for example at
`/opt/silicone-shadows`, install its dependencies, and run:

```sh
sudo admin/setup-service-user.sh /opt/silicone-shadows
```

This creates a non-login `silicone-shadows` operating-system account and seeds
private mutable state under `/var/lib/silicone-shadows/`. The Git checkout stays
read-only except for its ignored catalog cache.

Copy and customize:

- `admin/silicone-shadows.service.example`
- `admin/nginx.conf.example`

Replace `APP_DIR` and `DOMAIN`. The nginx template expects an existing
Let's Encrypt certificate under `/etc/letsencrypt/live/DOMAIN/`. Validate the
nginx configuration before enabling either service.

The service listens only on `127.0.0.1:8000`; nginx terminates HTTPS and proxies
the public subdomain to it. The template enforces the intended host, limits
request size and guest traffic, disables access logging, and does not buffer
guest uploads to disk.

Never use `--no-secure-cookies` for a public deployment. That option exists
only for direct local HTTP testing.

## Application updates

Put `SILICONE_SHADOWS_SERVER` and `SILICONE_SHADOWS_USER` in the ignored
`.env` file as described in [development.md](development.md). Preview the
runtime differences without changing production:

```sh
admin/deploy.sh
```

Deploy the current worktree with:

```sh
admin/deploy.sh --apply
```

A clean worktree is required by default. To deliberately deploy uncommitted
changes for testing, use:

```sh
admin/deploy.sh --apply --allow-dirty
```

The script runs the test suite, stages and checksum-verifies the runtime files,
backs up the current deployment, publishes non-HTML assets before HTML, and
runs `admin/smoke_check.py` against the public site. The smoke checks load the
pages and data endpoints, confirm the authentication boundary, and run one real
guest background removal, which loads the model as the editor would. The
service must then stay up without restarting. Backend deployments also back up
SQLite and restart the service, whose peak memory plus swap must then stay
within the budget set in the script. Static-only deployments keep the running
process, so they report its memory without enforcing the budget: its peak
reflects the whole uptime, not the deployed change.
Failed checks restore the prior code; database backups are never restored
automatically. A verified deployment removes all staged files and keeps the 10
newest backups, including their database copies. Copy a backup elsewhere to
keep it longer.

The smoke checks also work on their own from any machine:

```sh
.venv/bin/python admin/smoke_check.py https://shadows.qtng.dev
```

Dataset files are deliberately excluded; use `admin/release_dataset.py` for
dataset synchronization and releases. Dependency changes are also refused so
the production virtual environment and its requirements file can be updated
deliberately.

## Storage and operation

Run one hosted process; SQLite and the filesystem intentionally have no
multi-instance coordination. Back up `state.sqlite3`, `pending/`, and `dataset/`
together. Copy reviewed dataset changes from `/var/lib/silicone-shadows/dataset/`
into a maintainer checkout before committing or releasing them.

Guest processing allows five rembg jobs per network address per ten minutes,
one live job per address, and one global processing worker. Archive creation
requires a short-lived, single-use proof from a completed rembg job.

Guest uploads may briefly use an operating-system temporary file while FastAPI
parses the request. The file is closed after its bounded read and is not added
to SQLite or persistent application storage. Authenticated independent-product
submissions retain their source and finished artifacts for moderation.

Fantasy Toybox currently omits part of its new Let's Encrypt chain. The app
adds the official bundled ISRG Root YE certificate to Python's normal trust
store while retaining certificate and hostname verification for catalog and
image downloads.
