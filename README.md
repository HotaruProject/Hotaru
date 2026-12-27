<div align="center">
  <img src="https://raw.githubusercontent.com/HotaruProject/Hotaru/main/hotaru/assets/banner.png" alt="Hotaru banner" width="100%">
  <br /><br />

[![Python][python-badge]][python-url]
[![GoyGram][goygram-badge]][goygram-url]
[![License][license-badge]][license-url]
<br />
[![Sandbox][sandbox-badge]][sandbox-url]
[![Website][website-badge]][website-url]
[![Telegram][telegram-badge]][telegram-url]
[![Stars][stars-badge]][stars-url]

  <p>A Telegram userbot built on GoyGram with Linux namespace sandboxing.</p>
</div>

> [!TIP]
> Visit the interactive 3D web portal and developer documentation at **[hotaruproject.github.io](https://hotaruproject.github.io/)**.

> [!NOTE]
> Hotaru isolates third-party code at the OS level. Each module runs in its own Linux mount and network namespace, so untrusted scripts cannot read your session files, encryption keys, or system directories.

## Security and architecture

### Linux namespace isolation

Third-party modules (`.hmod`) execute inside dedicated Linux namespaces (`CLONE_NEWNS`, `CLONE_NEWIPC`, `CLONE_NEWUTS`, `CLONE_NEWNET`). Worker processes run in private tmpfs mounts, drop privileges to user `nobody` (`uid: 65534`), and communicate strictly over UNIX pipes. An installed module cannot access files outside its directory or read credentials in memory.

### Explicit capability permissions

Modules declare required capabilities in their metadata:
- `mt`: direct raw Telegram MTProto calls via `ctx.tg.call` (standard messaging and all 292 contextual methods require no capabilities)
- `state`: module-scoped persistent SQLite key-value storage
- `net`: outbound network traffic (HTTP, WebSocket, TCP)
- `files`: isolated temporary workspace filesystem access
- `shell`: sandboxed command execution in namespace jail

If a module does not declare the `net` capability, the kernel network namespace blocks all outbound sockets for that process.

### GoyGram async core

Hotaru uses GoyGram for MTProto transport, with an asynchronous Python interface and a native Rust network engine. Hotaru keeps secret chats disabled; modules cannot send secret-chat RPCs or read their updates.

### Web dashboard and Telegram Mini App

Telegram Serverless hosts Singularity on Hotaru’s existing inline bot. Hotaru collects system metrics and Observatory events locally and publishes the latest snapshot to that bot’s Serverless database. Only the Telegram account that owns the Hotaru instance can read it.

Hotaru opens the official @BotFather Mini App through the existing Telegram session. It finds or creates the inline bot, reads its Bot API token and configures inline mode and feedback without sending chat commands to BotFather. The same Mini App provides the Serverless CLI token, which Hotaru verifies against the inline bot and saves in encrypted state. It then builds and deploys the dashboard without asking for a token or URL. Run `.dash` to open it. Telegram must have granted Serverless access to the bot.

On first setup, leave the inline bot username blank to generate a short name. If BotFather says a name is taken, Hotaru tries another and verifies the bot it creates.

Dashboard setup uses Node.js 20+ and Chromium. Docker includes Chromium. On other installs Hotaru uses an installed Chromium or downloads Playwright's browser on first setup. The deployment keeps the bot's MTProto update transport and only publishes the dashboard.

### Encrypted master vault

Session strings, database entries, and authorization keys are stored on disk encrypted with AES-GCM in `sanctuary/hotaru.vault`. Automatic rotation creates backup archives for state recovery.

### FloodWait guard

The `shield` module tracks Telegram API call rates in a sliding sample window. When request volume approaches Telegram limits, it pauses calls locally to prevent account bans and temporary floodwait restrictions.

### Multi-account supervisor

A single Hotaru instance can run multiple accounts concurrently. The supervisor handles separate MTProto sessions, routes commands to the active profile, and keeps state isolated between accounts.

## Requirements

- Linux (x86_64 or aarch64)
- Python 3.13 or newer
- Telegram API ID and API Hash from [my.telegram.org](https://my.telegram.org)
- A Telegram account that can manage its inline bot through [@BotFather](https://t.me/BotFather)
- `uv` package manager (installed automatically by the setup script)

## Installation

The installer provisions FFmpeg and ffprobe through the system package manager. On Linux, if the system pair is unavailable, an administrator can put a trusted, self-contained pair named `ffmpeg` and `ffprobe` in `/opt/hotaru-media`. The binaries and directory must be owned by root and writable only by root. Hotaru mounts the tools read-only. Running them still requires the module’s shell capability.

Run the interactive installer:

```bash
curl -fsSL https://raw.githubusercontent.com/HotaruProject/Hotaru/main/install.sh | bash
```

> [!TIP]
> The setup script installs system packages, prompts for your Telegram credentials, and sets up your preferred deployment: direct host systemd service, Docker Compose, or Proxmox LXC.

<details>
<summary><b>Docker Compose</b></summary>

Hotaru includes Compose manifests with namespace sandbox support:

```bash
git clone -b main https://github.com/HotaruProject/Hotaru.git
cd Hotaru
docker compose run --rm hotaru
docker compose up -d
```

</details>

<details>
<summary><b>Proxmox VE and LXC</b></summary>

Run the LXC setup script to create an isolated container with unconfined nesting:

```bash
git clone -b main https://github.com/HotaruProject/Hotaru.git
cd Hotaru
bash lxc/create.sh
```

</details>

<details>
<summary><b>Manual setup (uv)</b></summary>

Clone the repository and start the onboarding wizard:

```bash
git clone -b main https://github.com/HotaruProject/Hotaru.git
cd Hotaru
uv sync
uv run python -m hotaru
```

</details>

> [!WARNING]
> Never share your `sanctuary/` folder or `hotaru.vault` key. They contain your active Telegram sessions and master encryption secrets.

## Commands

Send these from your account in any Telegram chat:

| Command | Action |
| --- | --- |
| `.help` | Open the interactive module catalog and help cards |
| `.ping` | Check MTProto gateway latency and connection health |
| `.dash` | Open the existing inline bot’s Singularity Mini App |
| `.addaccount` | Add another Telegram account to the supervisor pool |
| `.shield` | View API call rates and adjust FloodWait protection |
| `.config` | Open the interactive runtime settings editor |
| `.backup` | Create an encrypted backup archive of state and sessions |
| `.restart` | Reload kernel processes and active modules |

## License

This project is licensed under the GNU Affero General Public License v3.0 (AGPL-3.0). See [LICENSE](LICENSE) for details.

[python-badge]: https://img.shields.io/badge/Python-3.13+-3776AB.svg?style=for-the-badge&logo=python&logoColor=white
[python-url]: https://www.python.org/
[goygram-badge]: https://img.shields.io/badge/GoyGram-2.0.0-F58220.svg?style=for-the-badge&logo=telegram&logoColor=white
[goygram-url]: https://pypi.org/project/goygram/
[license-badge]: https://img.shields.io/badge/License-AGPL_3.0-blue.svg?style=for-the-badge
[license-url]: LICENSE
[sandbox-badge]: https://img.shields.io/badge/Security-Namespaces_Sandbox-000000.svg?style=for-the-badge&logo=linux&logoColor=white
[sandbox-url]: #linux-namespace-isolation
[website-badge]: https://img.shields.io/badge/Website-HotaruWeb-000000.svg?style=for-the-badge&logo=githubpages&logoColor=white
[website-url]: https://hotaruproject.github.io/
[telegram-badge]: https://img.shields.io/badge/Telegram-Community-2CA5E0.svg?style=for-the-badge&logo=telegram&logoColor=white
[telegram-url]: https://t.me/hotaru_ub
[docker-badge]: https://img.shields.io/badge/Docker-Ready-2496ED.svg?style=for-the-badge&logo=docker&logoColor=white
[docker-url]: #installation
[stars-badge]: https://img.shields.io/github/stars/HotaruProject/Hotaru?style=for-the-badge&logo=github&color=181717
[stars-url]: https://github.com/HotaruProject/Hotaru/stargazers
