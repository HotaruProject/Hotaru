# Hotaru SDK

Write Telegram commands as Python classes, keep translations and resources alongside them, then build one TAR.ZST `.hmod` file for Hotaru.

## Install from PyPI

```sh
uv tool install hotaru-sdk
```

Use Python 3.11 or newer. In Termux install the system tools first with `pkg install python uv zstd`. To update later, run `uv tool upgrade hotaru-sdk`.

## Create your first module

Orbit is the sample module you create in this tutorial. You can choose a different project name. The generator creates a greeting command with English and Russian translations.

```sh
hotaru-sdk new orbit
cd orbit
hotaru-sdk check
hotaru-sdk build --frozen
hotaru-sdk inspect dist/orbit.hmod
```

Open `src/orbit/cogs/greetings.py` to edit the command. Run `hotaru-sdk build --frozen` again after changes. Send `dist/orbit.hmod` to Saved Messages and reply with `.ld` in an SDK-compatible Hotaru installation. Review permissions before approving. Try `.hello Sam`.

[Read the complete Orbit source](https://hotaruproject.github.io/#docs/sdk-orbit) or [follow the tutorial](https://hotaruproject.github.io/#docs/sdk-quickstart).

## Dependencies and local execution

Use `hotaru-sdk add httpx` to lock a dependency. Run `hotaru-sdk build --offline` to include wheels for the current platform and Python version. Use `uv tool install "hotaru-sdk[signing]"` for signing and verification.

The standalone installation builds modules without Telegram. The optional `run` and `dev` commands require the full Linux runtime and its sandbox in the same environment. See [the simulator guide](https://hotaruproject.github.io/#docs/sdk-cli).
