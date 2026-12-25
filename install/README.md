# The new install

One download per platform holds everything XO Space needs: Python 3.14, the exact libraries, Space and the built UI. The
person's machine needs `curl` and `tar`, nothing else. The old `install.sh`, `cowork-api.sh` and `uninstall.sh` at the top
of the repo still work and are not used by anything here.

```
curl -fsSL <address of install.sh> | sh      # installs, starts, opens the browser

xo-space start | stop | restart | status | logs | open
xo-space update | rollback | doctor | uninstall
xo-space start-at-login on | off
xo-space agent [list | install [NAME]]
xo-space run                                  # stays in this terminal: for a sandbox image or a container
```

## Where things go

```
~/.local/share/xo-space/                  XO_SPACE_HOME moves it
  install.json                            which state folder this install uses
  versions/2.4.0/                         one unpacked download, never edited
    VERSION                               the version, one line
    bin/xo-space                          sh, runs install/main.py on the Python beside it
    python/                               Python and the libraries
    app/                                  the repo's files that Space needs, this folder included
    ui/                                   xo-coworker's built pages, when ui-build.json names a download
  current -> versions/2.4.0               the version in use
~/.local/bin/xo-space -> ~/.local/share/xo-space/current/bin/xo-space

~/.quirq/                                 QUIRQ_STATE_ROOT moves it; an old install's folder is used where it is
  settings/space.env                      the person's own settings, KEY=value (an old checkout's .env is copied here once)
  logs/xo-space.log
  install/                                this folder's own state
    settings.json                         port, host, projects folder, PATH, start at login
    running.lock                          held for as long as Space runs: one Space per state folder
    command.lock                          held by a command that changes something: one at a time
    state.json                            what runs now: process ids, version, port, phase
    update.json                           an update that has not been proven healthy yet
    backups/<time>-<version>/xo.db        the database before each update; the last two are kept
```

## Who does what

| File | What it does |
|---|---|
| `install.sh` | The one line. Finds the platform, downloads, checks the checksum, unpacks, hands over to `xo-space setup` |
| `build.py` | Builds one download, on the platform it is for |
| `requirements.in`, `requirements.lock` | What Space uses, and the exact versions with checksums |
| `python-build.json`, `ui-build.json` | The exact Python and UI builds, with checksums |
| `main.py`, `command/` | The `xo-space` command, standard library only |
| `run_space.py` | Starts `server.py`. Its own name keeps the old scripts, which stop anything called `server.py`, away from it |

`command/supervisor.py` is the one thing that keeps Space running. systemd, launchd, a container and the plain background
process all start the same `xo-space run`, which takes the lock, starts the server, starts it again when it ends by
itself, and stops only the process it started.

## How it runs, and where it can't start by itself

| Machine | What keeps Space running | Starts at login |
|---|---|---|
| Linux and WSL with systemd | a user service | yes |
| macOS | a launchd agent | yes |
| no service manager (many cloud workspaces) | a plain background process | no: put `xo-space start` in the workspace's own start script |
| a container or sandbox image | `xo-space run` as its main process, best with `docker run --init`; set `HOST=0.0.0.0` | with the container |

Where an agent's own gateway runs under Space, `xo-space` stays a plain process and says why: restarting a service would
end that gateway. This goes when the gateways have services of their own.

## The web pages

`ui-build.json` names a build of xo-coworker. While it names no download, a build has no pages: `setup` and `doctor` say
so. To use a local build, put `XO_UI_DIR=/full/path/to/xo-coworker` in `~/.quirq/settings/space.env` and run
`xo-space restart`. xo-coworker has no licence yet, so a download that holds its files is never uploaded anywhere.

## How it is tested

`tests/test_new_install_*.py` use stand-ins and a temporary home folder. `.github/workflows/new-install.yml` builds every
platform and runs `clean-machine-test.sh` there: install, service, crash, update, rollback, broken update, uninstall.
`add-ui-for-test.sh` builds the web pages on the test machine itself. Never run these two scripts on a machine you use.

## A release

A release is a folder of files, on GitHub or anywhere else (`XO_SPACE_RELEASES` names another address or a local folder):

```
<base>/latest/download/<file>             the newest release
<base>/download/v2.4.0/<file>             one release

release.json                              {"version": "2.4.0", "files": {"linux-x86_64": {"name": "xo-space-linux-x86_64.tar.gz",
                                            "sha256": "…", "size": 1}, …}}
SHA256SUMS                                the same checksums, one "<sha256>  <name>" per line
xo-space-<platform>.tar.gz                holds one folder, xo-space/, with VERSION, bin, python and app in it
```

Platforms: `linux-x86_64`, `linux-arm64`, `macos-x86_64`, `macos-arm64`.
