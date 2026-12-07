# Deploying CBS Portal on a UGREEN NAS

This is for a trial run with a small group. It is not yet a hardened production setup: see "Before real use" at the end.

## What you need

- The UGREEN NAS with Docker (UGOS Docker app) installed.
- SSH access to the NAS, or a terminal on the NAS.
- This repository: https://github.com/anilfusion/cbsbooks
- Tailscale on the NAS and on each person's device, for access from outside your home network.

## 1. Check the CPU type

Run `uname -m` on the NAS.

- `x86_64`: the standard image works.
- `aarch64`: the image must be built on the NAS itself. The compose file builds locally, so this still works.

## 2. Get the code

```bash
cd /volume1/docker            # or any folder you use for Docker projects
git clone https://github.com/anilfusion/cbsbooks.git cbs-portal
cd cbs-portal
```

## 3. Create `.env`

```bash
cp .env.example .env
```

Edit `.env` and set:

| Setting | Value |
|---|---|
| `CBS_ENV` | `prod` |
| `CBS_DB_PASSWORD` | a long random value, e.g. `python3 -c "import secrets;print(secrets.token_urlsafe(32))"` |
| `CBS_SESSION_SECRET` | a different long random value |
| `CBS_COOKIE_SECURE` | `false` if you reach the portal over plain HTTP (LAN or Tailscale IP), otherwise leave unset |
| `CBS_BANK_DATA_KEY` | the key you generated for the local run. **Keep a copy outside the NAS.** |

Keep `.env` out of git and out of shared folders.

## 4. Start the portal

```bash
docker compose up -d --build
```

The first build takes a few minutes. The app applies database migrations on start.

Open `http://<NAS-IP>:8000/login` from the same network.

## 5. Accounts

The only way to create the first admin is the seed script, which also creates demo users with known passwords. Run it once, then deal with those accounts straight away:

```bash
docker compose run --rm app python scripts/seed.py
```

1. Sign in as `admin@cbs.local` with the demo password and change it.
2. Change the passwords of the other demo accounts, or disable them, so no known password works on the NAS.
3. Create the real users from the admin screen and set each user's time zone.

## 6. Access from outside your home

Use Tailscale. Do not open a port on your router.

1. Install Tailscale on the NAS and sign in.
2. Install Tailscale on each user's device and sign in to the same tailnet.
3. Users open `http://<NAS-tailscale-name>:8000/login` (or the Tailscale IP).

Because this is plain HTTP, set `CBS_COOKIE_SECURE=false` in `.env`, then run `docker compose up -d` again.
If you later enable HTTPS through Tailscale (`tailscale serve`), remove that line so the cookie is HTTPS-only again.

## 7. Restarts

The compose file sets `restart: unless-stopped` on both containers. In UGOS, also enable Docker's start-on-boot setting so the containers come back after a reboot.

## 8. Backups

Test the backup once by hand, then schedule it daily:

```bash
sh deploy/ugreen/backup.sh /volume1/backups/cbs
```

Copy the backups to a second drive or cloud storage. A NAS does not protect against theft, fire or ransomware.

To restore the database from a dump:

```bash
docker exec -i cbs-portal-db pg_restore -U cbs -d cbs_portal --clean < /volume1/backups/cbs/db_<stamp>.dump
```

## 9. Updating

```bash
git pull
docker compose up -d --build
```

## Before real use

- Change the admin and contractor passwords from the demo ones.
- Confirm the backup restores on a test copy.
- Decide who can sign in, and check each user's role and time zone.
- Plan HTTPS (Tailscale serve or a reverse proxy) before anything beyond a small trial.
- Remember the NAS and the internet connection are single points of failure. A UPS helps with power.
