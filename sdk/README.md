# Hotaru SDK

Build multi-file Telegram modules with typed commands, Cogs, translations, assets and locked dependencies. The standalone CLI works with Python 3.11 or later.

## Install

On Linux, use `python -m pip install 'hotaru-sdk[fast]'` in a virtual environment for the Python Zstandard bindings and uv. With a system `zstd` executable and pip you can use the base package. On Windows and macOS use `python -m pip install hotaru-sdk`.

In Termux run `pkg install python python-pip zstd`, then `python -m pip install hotaru-sdk`.

## Build a module

```sh
hotaru-sdk doctor
hotaru-sdk new orbit
cd orbit
hotaru-sdk cog tools
hotaru-sdk check
hotaru-sdk build --frozen
hotaru-sdk inspect dist/orbit.hmod
```

Send `dist/orbit.hmod` to Saved Messages and reply with `.ld` in an SDK-compatible Hotaru installation. Review the permissions before approving. Each SDK package contains a single Zstandard-compressed USTAR archive.

Use `hotaru-sdk add httpx` to lock a dependency. With pip, hashes cover the wheels resolved for the current platform. For native dependencies, match the target platform and Python version. Use `hotaru-sdk build --offline` to include compatible wheels. Install `hotaru-sdk[signing]` to sign and verify packages.

The `run` and `dev` commands require the full Hotaru runtime with its Linux sandbox. The standalone package does not start Telegram.

[Documentation](https://hotaruproject.github.io/#docs/sdk-start)
