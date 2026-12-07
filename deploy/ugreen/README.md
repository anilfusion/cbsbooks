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
| `CBS_COOKIE_SECURE` | leave unset (the default for `prod` is HTTPS-only cookies, which the Tailscale HTTPS setup needs) |
| `CBS_BANK_DATA_KEY` | the key you generated for the local run. **Keep a copy outside the NAS.** |

Keep `.env` out of git and out of shared folders.

## 4. Start the portal

```bash
docker compose up -d --build
```

The first build takes a few minutes. The app applies database migrations on start.

The portal listens on port 8000 on the NAS. Do the HTTPS setup in step 6 before users sign in, because the session cookie only works over HTTPS on a `prod` install.

## 5. Accounts

The only way to create the first admin is the seed script, which also creates demo users with known passwords. Run it once, then deal with those accounts straight away:

```bash
docker compose run --rm app python scripts/seed.py
```

1. Sign in as `admin@cbs.local` with the demo password and change it.
2. Change the passwords of the other demo accounts, or disable them, so no known password works on the NAS.
3. Create the real users from the admin screen and set each user's time zone.

## 6. Access from outside your home, over HTTPS

Use Tailscale, with `tailscale serve` in front of the portal. Do not open a port on your router, and do not use `tailscale funnel`: funnel makes the site public on the internet, while serve keeps it to your tailnet.

1. In the Tailscale admin console, turn on **MagicDNS** and **HTTPS certificates** for the tailnet.
2. Install Tailscale on the NAS and sign in.
3. On the NAS, start the HTTPS proxy in front of the portal:

   ```bash
   tailscale serve --bg 8000
   tailscale serve status
   ```

   `serve status` shows the address, in the form `https://<nas-name>.<tailnet>.ts.net`.
4. Install Tailscale on each user's device and sign in to the same tailnet.
5. Users open the `https://…ts.net` address from step 3.

Keep `CBS_COOKIE_SECURE` unset, as in step 3. The app already trusts the forwarded headers from the proxy, so the cookie is sent over HTTPS.

If the NAS's Tailscale is installed as a container rather than an app on the host, `tailscale serve` has to run inside that container. Check which one you have before step 3.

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
- Confirm the `https://…ts.net` address loads the login page from a phone that is off your home Wi-Fi.
- Anyone who joins your tailnet can reach the portal, so limit the tailnet to the people who should use it.
- Remember the NAS and the internet connection are single points of failure. A UPS helps with power.
