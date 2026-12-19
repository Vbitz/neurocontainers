# Neurodesk Builder

Reusable single-container TUI frontend for building, testing, running, and packaging [Neurocontainers](https://github.com/NeuroDesk/neurocontainers) recipes across Linux, macOS, and Windows using `linuxemu` (zero Docker, Apptainer, or host Python required).

## Features

- **Zero-config recipe sync:** Auto-detects a local Neurocontainers checkout in your current working directory (`[local]`), or clones/pulls `NeuroDesk/neurocontainers` into `~/.cache/neurodesk-builder/neurocontainers` (with `--ref <branch|tag|sha>` and `--repo <path|url>`).
- **Rich live build dashboard:** Consumes `linuxemu build --progress-json` to render a live step progress bar, per-step timing table, rolling output viewport, post-build summary card, and verification table (with automatic `--plain` fallback for CI/pipes).
- **Zero nested emulation:** Delegates container builds, execution, and bundling natively to the host `linuxemu` engine via `/.linuxemu/host-build`, `/.linuxemu/host-run`, and `/.linuxemu/host-bundle`.
- **Full workflow subcommands:**
  - `neurodesk-builder` — interactive recipe picker wizard
  - `neurodesk-builder list [query]` — search recipes
  - `neurodesk-builder info <recipe>` — display recipe metadata, deploy binaries, options, and tests
  - `neurodesk-builder generate <recipe> [-o DIR]` — emit `Dockerfile`, `README.md`, and staged context
  - `neurodesk-builder <recipe> [--variant NAME] [--option K=V] [--test] [--bundle]` — build `.simg`, optionally verify and package as a standalone executable
  - `neurodesk-builder run <image.simg> [args...]` — execute a container's entrypoint
  - `neurodesk-builder exec <image.simg> <cmd> [args...]` — run a command inside an image
  - `neurodesk-builder shell <image.simg>` — interactive shell inside an image
  - `neurodesk-builder bundle --simg <image.simg> -o <exe>` — package any `.simg` as a standalone binary

## Building & Packaging

Build the container image with `linuxemu build`:

```sh
linuxemu build -f tools/neurodesk_builder/Dockerfile -o neurodesk-builder.simg tools/neurodesk_builder
```

Package it into a standalone executable (automatically inheriting the `Dockerfile` `ENTRYPOINT`, `WORKDIR`, and `ENV`):

```sh
linuxemu bundle \
  --simg neurodesk-builder.simg \
  -o neurodesk-builder \
  --name neurodesk-builder \
  --bind-cwd /work \
  --bind-cache /cache \
  --cache-name neurodesk-builder \
  --allow-host-bridge
```
