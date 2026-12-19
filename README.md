# Pulse

*[Leer en español](./README.es.md)*

Lightweight self-hosted dashboard for checking and notifying updates on Docker containers and self-hosted applications.

Pulse exists to replace combinations that are heavier than necessary for a simple task: knowing whether a newer version of your containers is available, without running a headless browser just to keep a Distill-style extension watching release pages, and without the inconsistencies that tools like Watchtower or WUD have when it comes to correctly identifying the actual latest version of each image.

## Screenshots

### Dark mode
![Dark mode](./docs/screenshot-dark.png)

### Light mode
![Light mode](./docs/screenshot-light.png)

| Add Service | Config |
|---|---|
| ![Add Service](./docs/screenshot-add.png) | ![Config](./docs/screenshot-config.png) |

### Mobile view

<table>
<tr>
<td><img src="./docs/screenshot-mobile.png" width="220"></td>
<td><img src="./docs/screenshot-mobile-light.png" width="220"></td>
</tr>
</table>

## What it does

- Watches images on **Docker Hub**, **GHCR** (and generic OCI registries) and **GitHub repos** from a single dashboard.
- Automatically detects how to compare each service's version (semver, semver with a known build suffix like LinuxServer's, date-based versioning, digest of a pinned image, or a floating tag like `latest`/`release`), instead of applying one generic heuristic to everything.
- Automatically imports the containers you already have running by reading the Docker socket, and excludes itself.
- Syncs the installed version with the real running container before every check, so if you update something on your own (e.g. through Portainer), Pulse picks it up automatically.
- Sends Telegram notifications when a real update is available.
- Traffic-light status on the dashboard:
  - 🟢 Green — up to date
  - 🟡 Yellow — update available
  - 🔴 Red — check failed (or not checked yet)
  - ⚪ Gray — checking paused for that service
- Configurable check interval and time window, right from the dashboard.
- Built to be resource-light: no browser, no heavy dependencies.

## Installation

You have two options: use the prebuilt image (faster, no need to clone the repo) or build it yourself from source.

### Option A: Use the prebuilt image (recommended)

1. Create a folder for Pulse with a `config` subfolder inside:

   ```bash
   mkdir -p pulse/config && cd pulse
   ```

2. Download [`docker-compose-image-example.yml`](./docker-compose-image-example.yml) and [`.env.example`](./.env.example) from this repo into that folder, and rename them to `docker-compose.yml` and `.env` respectively. Fill in `.env` with your own values, including the required dashboard password.

3. Start it:

   ```bash
   docker compose up -d
   ```

4. Open the dashboard at `http://<your-server>:8060`.

### Option B: Build from source

1. Clone the repository:

   ```bash
   git clone https://github.com/Nolandrg/pulse.git
   cd pulse
   ```

2. Rename [`docker-compose-example.yml`](./docker-compose-example.yml) to `docker-compose.yml`, and `.env.example` to `.env`. Fill in `.env` with your own values, including the required dashboard password.

3. Build and start:

   ```bash
   docker compose build --build-arg PULSE_VERSION="$(git describe --tags --always)" pulse
   docker compose up -d pulse
   ```

4. Open the dashboard at `http://<your-server>:8060`.

## Configuration

Environment variables (set in your `.env` or directly in `docker-compose.yml`):

| Variable | Required | Description |
|---|---|---|
| `PULSE_AUTH_USER` | No | Dashboard username (defaults to `pulse`) |
| `PULSE_AUTH_PASSWORD` | Yes | Dashboard password. Pulse refuses to start if it is missing. |
| `TELEGRAM_TOKEN` | No | Your Telegram bot token, used to send update notifications |
| `TELEGRAM_CHAT_ID` | No | Chat/user ID that receives the notifications |
| `TZ` | No | Container timezone (e.g. `Europe/Madrid`) |
| `DEFAULT_INTERVAL` | No | Default check interval in minutes, used only if none is saved yet (defaults to 30) |
| `GITHUB_TOKEN` | No | Personal GitHub token, raises the rate limit from 60 to 5000 requests/hour. Can also be set later from the dashboard, under Config |

Everything else (interval, check time window, watched services) is managed from the web dashboard, not from a file. `config/servicios.json` is created automatically on first run and is not pushed to the repository. If you save a GitHub token from the dashboard, it is stored locally in that file; its value is never sent back to the browser. HTTP Basic authentication must be used behind HTTPS (for example, through a reverse proxy) whenever the dashboard is reachable over an untrusted network.

## Basic usage

- **Importar (Import)**: scans the containers currently running on the host and adds them to the dashboard automatically.
- **Añadir Servicio (Add Service)**: manually registers a service that isn't a local container (for example, a program installed directly on the system).
- Click a service's **name** to go to its source page (GitHub repo, or Docker Hub/GHCR tags).
- Click a service's **LED** to force an immediate check for that service.
- Click the number in the **V. ACTUAL** column to manually correct the installed version.
- Use **Edit** in a service's controls to change its provider, lookup identifier, installed version, or reference URL. Existing pause, notification, comparison mode, and other service state are preserved. Clear the URL to restore the automatically generated link.

### ⚠️ Important difference: Docker containers vs. system-installed programs

- For a **Docker container**, the LED does two things at once: it re-reads what version is actually running (in case you updated it yourself, with Portainer, Dockge, etc.) and checks for the latest one online. That's why clicking the LED after an update is enough.
- For a **program installed directly on the operating system** (GitHub type, no container -- e.g. AdGuard Home or Filebrowser in a typical install), Pulse **has no way to find out which version you have installed on its own** -- there's no socket or API equivalent to Docker's to ask the OS. The LED for these services only checks for the latest version available; **it never updates the installed one**.
  - If you update one of these programs by hand, you need to tell Pulse yourself: click the installed version number (V. ACTUAL column) and type in the new one. On save, it checks immediately whether you're already up to date.

## License

Pulse is distributed under **AGPL-3.0 with the Commons Clause** added. In short:

- You may use, modify and redistribute Pulse freely, including as part of a larger project (e.g. a Linux distribution).
- If you modify Pulse and offer it over a network (even for free), you're required to publish the source code of your changes.
- You may not sell Pulse, offer it as a paid service, or redistribute a commercial product whose primary value comes from Pulse, without the author's express permission.

See the [`LICENSE`](./LICENSE) file for the full legal text.

## Author

David Rebollo García ([@Nolandrg](https://github.com/Nolandrg))

Questions, suggestions or bug reports are welcome through GitHub Issues.
