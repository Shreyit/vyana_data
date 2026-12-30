# Install your own Vyana server

Your ring data goes from your phone to a server you run, over an encrypted connection. Pick where it
runs:

| | Home computer | Cloud server with a domain |
|---|---|---|
| Good for | Data stays at home, nothing to pay | Phone can sync from anywhere, always on |
| Keep in mind | Syncs only while the phone is on your home network and the computer is awake | Monthly cost, and the provider runs the machine that holds your data |

**Turn on disk encryption on that computer (FileVault, BitLocker, LUKS or your provider's disk
encryption): your readings are stored there unencrypted.** Anyone who can use the server can read
the data of every phone paired with it.

You need [Docker](https://docs.docker.com/get-docker/) with Compose, on Mac, Linux or Windows. Run
every command below in the `vyana_data/realtime` folder.

## Home computer

```sh
docker compose run --rm setup
docker compose up -d
docker compose run --rm setup pair
```

1. `setup` creates `.env` (random passwords and the upload token) and a certificate. The first run
   downloads and builds for a few minutes.
2. `up -d` starts the server. It also starts again by itself whenever Docker starts.
3. `pair` asks for this computer's address on your network, then shows a QR code (also saved as
   `pairing.png`). Scan it in the Vyana app. (The scan screen is not in a released app version yet.)

To find the address: Mac `ipconfig getifaddr en0`, Linux `hostname -I`, Windows `ipconfig`. Give the
computer a fixed address in your router. If the address does change, run
`docker compose run --rm setup pair --host <new address>` and scan again; nothing else changes.

If the phone can't connect, allow Docker through the computer's firewall (port 8443), and check that
both are on the same network. Guest networks often keep devices apart.

## Cloud server with a domain

1. Point your domain (for example `ring.example.com`) at the server.
2. Open ports 80 and 443 in the provider's firewall. Nothing else needs to be open.
3. Run:

```sh
docker compose run --rm setup --domain ring.example.com
docker compose up -d
docker compose run --rm setup pair
```

The server gets and renews a Let's Encrypt certificate by itself. The first one can take a minute.
If it doesn't work, `docker compose logs caddy` says why.

## Look at your data

On the server itself, open Grafana at <http://localhost:3000>. The user is `admin` and the password is
`VYANA_GRAFANA_PASSWORD` in `.env`. For a cloud server, first run
`ssh -L 3000:localhost:3000 <server>` on your own computer. Only the phone's port is open to the network.

## Update

```sh
git pull
docker compose pull --ignore-buildable
docker compose up -d --build
```

Make a backup first.

## Back up and restore

```sh
docker compose stop
docker compose run --rm backup
docker compose start
```

This writes `vyana-backup.tgz` with your data, passwords and certificate. The file is not encrypted, so
keep it somewhere safe that isn't this computer. To restore, on this or a new computer, put the file in
the `realtime` folder. **This replaces what is there now:**

```sh
docker compose stop
docker compose run --rm restore
docker compose up -d
```

Phones stay paired. If the address changed, pair them again.

## Lost phone, or deleting data

- **A paired phone or pairing code got lost:** run `docker compose run --rm setup --force`, then
  `docker compose up -d --force-recreate`, and pair your phones again. The old token stops working.
  Grafana keeps its old password until you run the command that `setup` prints.
- **Delete one phone's data:** `docker compose run --rm forget <install id>`. This can't be undone, and
  that install can never upload again. To list the ids, run this query at <http://localhost:9000>:
  `select iid, max(ts) from ring_info`. Older backups still contain the data.
- **Delete everything:** `docker compose --profile "*" down -v`, then delete the `realtime` folder.
