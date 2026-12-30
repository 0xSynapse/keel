# Homebrew Installation Guide for `Keel`

`Keel` (`keel`) is packaged as a zero-pip-dependency Homebrew formula (`Formula/keel.rb`) using Homebrew `python@3.13` and local PostgreSQL.

## 1. Install from Public Homebrew Tap (Recommended)

```bash
brew tap 0xSynapse/keel
brew install 0xSynapse/keel/keel
keel --version
```

## 2. Local Install from This Checkout

```bash
git clone https://github.com/0xSynapse/keel.git
cd keel
./scripts/brew-install-local.sh
```

What it does:
1. Runs `./scripts/package-release.sh` to create `dist/keel-3.3.0.tar.gz` (excluding `__pycache__`, `snapshots/`, and `reports/`).
2. Creates/updates the local Homebrew tap `local/keel` with the tarball `file://` URL and exact SHA-256.
3. Installs/reinstalls `local/keel/keel` into `$(brew --prefix)/bin/keel`.

Whenever you modify code under `monitor/`, re-run `./scripts/brew-install-local.sh` to refresh the installed binary.

## 3. Database & Workspace Configuration

Ensure a PostgreSQL 14–17 service is running (or set `KEEL_DATABASE_URL` to a remote instance) and initialize `keel`:

```bash
brew install postgresql@17 && brew services start postgresql@17
createdb keel
keel db migrate
```

By default, Homebrew-installed `keel` stores runtime config, custom asset cards, snapshots, and reports under `~/.config/keel/` (auto-bootstrapped on first run from Homebrew `pkgshare`).

To bind global `keel` directly to a local clone's `monitor/` directory instead:

```bash
export KEEL_HOME="/path/to/keel/monitor"
```

Supported environment overrides (with automatic fallback to legacy `PMON_*` vars):
- `KEEL_HOME`: Base directory containing `config.yaml`, `assets/`, `snapshots/`, and `reports/`.
- `KEEL_CONFIG`: Explicit path to a custom `config.yaml`.
- `KEEL_DATABASE_URL`: PostgreSQL URL (default `postgresql:///keel`).
- `KEEL_SEC_USER_AGENT`: Required organizational User-Agent for SEC EDGAR Reverse DCF.
- If PostgreSQL or the target database is unavailable, `keel db status` prints `Error: ...` and exits non-zero.

## 4. Publishing a Dedicated Tap Repository (`homebrew-keel`)

1. Run `./scripts/package-release.sh` to produce `dist/keel-<version>.tar.gz` and copy its `SHA256`.
2. Upload the tarball to a GitHub release (e.g., `v2.0.0`).
3. Put `Formula/keel.rb` (with exact release `url` and `sha256`) into `0xSynapse/homebrew-keel`.
4. Anyone on macOS can then run `brew tap 0xSynapse/keel && brew install keel`.
