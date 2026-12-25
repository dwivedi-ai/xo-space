"""Every program and flag XO knows, by what it does. Tables only: ``tiers.py`` and the files beside it use them."""

from __future__ import annotations

import re

from services.cowork_agent.storm.review.options import Spec


def _spec(short: str = "", *long: str, optional: str = "") -> Spec:
    return Spec(short_valued=short, short_optional=optional, long_valued=frozenset(long))


def _flags(short: str, *long: str) -> frozenset[str]:
    """Flag names: each letter of ``short`` as ``-x``, plus the long ones."""
    return frozenset({f"-{letter}" for letter in short} | set(long))


# ── Reading commands ─────────────────────────────────────────────────────────

_GREP = _spec("efmABCdD", "--regexp", "--file", "--max-count", "--after-context", "--before-context", "--context",
              "--include", "--exclude", "--exclude-dir", "--label", "--devices", "--directories", "--binary-files")
#: Commands none of whose options writes a file, runs a program or prints the
#: environment (checked against each one's manual), so every flag is safe.
#: The Spec only tells their values from their operands.
READ_ANY_FLAG: dict[str, Spec] = {
    "ls": _spec("IwT", "--hide", "--ignore", "--width", "--tabsize", "--format", "--sort", "--time",
                "--time-style", "--quoting-style", "--indicator-style", "--block-size"),
    "cat": Spec(), "head": _spec("nc", "--lines", "--bytes"), "tail": _spec("ncs", "--lines", "--bytes",
                                                                            "--sleep-interval", "--pid"),
    "wc": Spec(), "pwd": Spec(), "stat": _spec("c", "--format", "--printf"), "du": _spec("dBtX", "--max-depth",
                                                                                        "--block-size", "--threshold",
                                                                                        "--exclude", "--time-style",
                                                                                        "--exclude-from",
                                                                                        "--files0-from"),
    "basename": _spec("s", "--suffix"), "dirname": Spec(), "realpath": _spec("", "--relative-to", "--relative-base"),
    "readlink": Spec(), "which": Spec(), "type": Spec(), "echo": Spec(), "printf": Spec(), "true": Spec(),
    "false": Spec(), "test": Spec(), "[": Spec(), "whoami": Spec(), "id": Spec(), "uname": Spec(),
    "diff": _spec("CUFIDXSL", "--unified", "--context", "--label", "--ifdef", "--show-function-line",
                  "--ignore-matching-lines", "--exclude", "--exclude-from", "--starting-file", "--to-file",
                  "--from-file", "--width", "--tabsize", "--color", "--palette"),
    "cmp": _spec("in", "--ignore-initial", "--bytes"), "md5sum": Spec(), "sha1sum": Spec(), "sha256sum": Spec(),
    "nl": _spec("bdfhilnsvw"), "cut": _spec("bcdf", "--bytes", "--characters", "--delimiter", "--fields",
                                            "--output-delimiter"),
    "column": _spec("cstoNRWHlOE"), "strings": _spec("ntTe", "--bytes", "--radix", "--target", "--encoding"),
    "od": _spec("AjNSwt", "--address-radix", "--skip-bytes", "--read-bytes", "--strings", "--width", "--format"),
    "hexdump": _spec("enfs"), "grep": _GREP, "egrep": _GREP, "fgrep": _GREP,
}
#: Commands that only read with these flags; any other flag asks.
READ_ONLY_FLAGS: dict[str, tuple[Spec, frozenset[str]]] = {
    "rg": (_spec("eEfgtTAmBCjMd", "--regexp", "--file", "--glob", "--iglob", "--type", "--type-not",
                 "--after-context", "--before-context", "--context", "--max-count", "--max-depth", "--threads",
                 "--max-columns", "--colors", "--sort", "--sortr", "--encoding"),
           frozenset({"-n", "-i", "-S", "-s", "-l", "-c", "-w", "-v", "-F", "-x", "-o", "-u", "-H", "-I", "-N", "-q",
                      "-L", "-z", "-U", "-P", "-a", "-e", "-f", "-g", "-t", "-T", "-A", "-B", "-C", "-m", "-j", "-M",
                      "-d", "--line-number", "--ignore-case", "--smart-case", "--case-sensitive",
                      "--files-with-matches", "--files-without-match", "--count", "--count-matches",
                      "--word-regexp", "--invert-match", "--fixed-strings", "--line-regexp", "--only-matching",
                      "--unrestricted", "--hidden", "--no-ignore", "--with-filename", "--no-filename",
                      "--no-heading", "--heading", "--json", "--files", "--type", "--type-not", "--glob", "--iglob",
                      "--regexp", "--file", "--after-context", "--before-context", "--context", "--max-count",
                      "--max-depth", "--follow", "--multiline", "--pcre2", "--text", "--color", "--colors",
                      "--column", "--vimgrep", "--sort", "--sortr", "--trim", "--max-columns", "--threads", "--null",
                      "--stats", "--quiet", "--type-list", "--encoding", "--no-messages", "--passthru"})),
    "sort": (_spec("ktS", "--key", "--field-separator", "--buffer-size"),
             frozenset({"-n", "-r", "-u", "-k", "-t", "-h", "-V", "-f", "-b", "-s", "-g", "-M", "-R", "-z", "-c",
                        "-C", "-S", "--numeric-sort", "--reverse", "--unique", "--key", "--field-separator",
                        "--human-numeric-sort", "--version-sort", "--ignore-case", "--stable", "--check",
                        "--general-numeric-sort", "--month-sort", "--random-sort", "--zero-terminated",
                        "--ignore-leading-blanks", "--buffer-size"})),
    "fd": (_spec("tedEgcj", "--type", "--extension", "--max-depth", "--min-depth", "--exclude", "--glob",
                 "--color", "--threads", "--size", "--changed-within", "--changed-before", "--owner"),
           frozenset({"-t", "-e", "-d", "-E", "-H", "-I", "-s", "-i", "-a", "-l", "-0", "-g", "-L", "-F", "-c", "-j",
                      "-p", "-u", "--type", "--extension", "--max-depth", "--min-depth", "--exclude", "--hidden",
                      "--no-ignore", "--case-sensitive", "--ignore-case", "--absolute-path", "--list-details",
                      "--print0", "--glob", "--follow", "--fixed-strings", "--color", "--full-path", "--size",
                      "--changed-within", "--changed-before", "--owner", "--threads", "--unrestricted"})),
    "tree": (_spec("LIP", "--charset", "--filelimit", "--sort", "--timefmt"),
             frozenset({"-a", "-d", "-f", "-L", "-I", "-P", "-h", "-s", "-C", "-n", "-J", "-i", "-D", "-p", "-u", "-g",
                        "-F", "-l", "--noreport", "--dirsfirst", "--gitignore", "--charset", "--filelimit", "--sort",
                        "--timefmt", "--prune", "--matchdirs", "--ignore-case"})),
    "file": (_spec("eFP", "--exclude", "--separator", "--parameter"),
             frozenset({"-b", "-i", "-L", "-z", "-s", "-k", "-N", "-0", "-r", "-h", "-E", "-e", "-F", "-P", "--brief",
                        "--mime", "--mime-type", "--mime-encoding", "--dereference", "--no-dereference",
                        "--uncompress", "--special-files", "--keep-going", "--no-pad", "--print0", "--raw",
                        "--exclude", "--separator", "--parameter", "--extension", "--apple"})),
    "date": (_spec("dfr", "--date", "--file", "--reference"),
             frozenset({"-u", "-I", "-R", "-d", "-f", "-r", "--iso-8601", "--rfc-email", "--rfc-3339", "--date",
                        "--file", "--reference", "--utc", "--universal"})),
}
#: Flags of reading commands that run another program: they only raise the
#: tier (the allowlist above already keeps them from running unasked).
RUNS_PROGRAMS = {"rg": frozenset({"--pre", "--pre-glob"}), "sort": frozenset({"--compress-program"}),
                 "fd": frozenset({"-x", "--exec", "-X", "--exec-batch"})}
#: Options of reading commands whose value is a file the command reads: judged
#: like any path it reads (a key read through `grep -f ~/.ssh/id_rsa` asks).
READ_FILE_OPTIONS = {
    **dict.fromkeys(("grep", "egrep", "fgrep"), frozenset({"-f", "--file", "--exclude-from"})),
    "rg": frozenset({"-f", "--file", "--ignore-file"}),
    "diff": frozenset({"--from-file", "--to-file", "--exclude-from", "-X"}),
    "date": frozenset({"-f", "--file", "-r", "--reference"}),
    "du": frozenset({"-X", "--exclude-from", "--files0-from"}),
}
#: Commands that show only names and file details (size, owner, times),
#: never what a file holds, whatever their flags: listing XO's state or a
#: CLI's home is not reading it. A credentials place stays a secret read even
#: listed. Their file-valued options (``READ_FILE_OPTIONS``) are content reads.
LISTS_ONLY = frozenset({"ls", "stat", "du"})
#: Commands whose first operand is a pattern, not a path.
PATTERN_FIRST = frozenset({"grep", "egrep", "fgrep", "rg"})
#: Commands whose operands are not paths at all.
NO_PATHS = frozenset({"echo", "printf", "test", "[", "true", "false", "date", "whoami", "id", "uname", "which",
                      "type", "pwd", "basename", "dirname"})
#: find's read-only expression words, and the ones that take a value.
FIND_SAFE = frozenset({"-name", "-iname", "-path", "-ipath", "-wholename", "-iwholename", "-regex", "-iregex",
                       "-type", "-xtype", "-maxdepth", "-mindepth", "-size", "-mtime", "-mmin", "-atime", "-amin",
                       "-ctime", "-cmin", "-newer", "-empty", "-readable", "-writable", "-executable", "-user",
                       "-group", "-perm", "-links", "-inum", "-samefile", "-print", "-print0", "-prune", "-not",
                       "-and", "-or", "-a", "-o", "-true", "-false", "-depth", "-follow", "-L", "-H", "-P", "-mount",
                       "-xdev", "-noleaf", "-daystart", "-quit", "-ls", "-printf", "-regextype", "!", "(", ")", ","})
FIND_VALUED = frozenset({"-name", "-iname", "-path", "-ipath", "-wholename", "-iwholename", "-regex", "-iregex",
                         "-type", "-xtype", "-maxdepth", "-mindepth", "-size", "-mtime", "-mmin", "-atime", "-amin",
                         "-ctime", "-cmin", "-newer", "-user", "-group", "-perm", "-links", "-inum", "-samefile",
                         "-printf", "-regextype"})
#: Commands that print the environment (which holds this session's tokens)
#: when given no arguments, or only these.
ENV_DUMPS = {"printenv": None, "env": (), "set": (), "export": ("-p",), "declare": ("-p", "-x", "-px")}


def _wrapper(short: str = "", *long: str, optional: str = "") -> Spec:
    """A wrapper's own options end at the command it runs."""
    return Spec(short_valued=short, short_optional=optional, long_valued=frozenset(long), permute=False)


#: Words that run the rest of the line as a command: how each reads its own
#: options, how many words it takes before the command (timeout's duration),
#: and every flag XO understands. An unknown flag may take a value and shift
#: which word is the command, so it is asked.
WRAPPERS: dict[str, tuple[Spec, int, frozenset[str]]] = {
    "nice": (_wrapper("n", "--adjustment"), 0, _flags("n", "--adjustment")),
    "nohup": (_wrapper(), 0, frozenset()),
    "time": (_wrapper("fo", "--format", "--output"), 0,
             _flags("pfoavq", "--format", "--output", "--append", "--verbose", "--quiet", "--portability")),
    "command": (_wrapper(), 0, _flags("pvV")),
    "builtin": (_wrapper(), 0, frozenset()),
    "exec": (_wrapper("a"), 0, _flags("cla")),
    "stdbuf": (_wrapper("ioe", "--input", "--output", "--error"), 0,
               _flags("ioe", "--input", "--output", "--error")),
    "ionice": (_wrapper("cnpPu", "--class", "--classdata", "--pid", "--pgid", "--uid"), 0,
               _flags("cnpPut", "--class", "--classdata", "--pid", "--pgid", "--uid", "--ignore")),
    "setsid": (_wrapper(), 0, _flags("cfw", "--ctty", "--fork", "--wait")),
    "timeout": (_wrapper("sk", "--signal", "--kill-after"), 1,
                _flags("skv", "--signal", "--kill-after", "--preserve-status", "--foreground", "--verbose")),
    "env": (_wrapper("uCS", "--unset", "--chdir", "--split-string"), 0,
            _flags("i0uvCS", "--ignore-environment", "--null", "--unset", "--debug", "--chdir", "--split-string")),
    "xargs": (_wrapper("adEILnPs", "--arg-file", "--delimiter", "--eof", "--replace", "--max-lines", "--max-args",
                       "--max-procs", "--max-chars", "--process-slot-var", optional="eil"), 0,
              _flags("adEILnPseil0oprtx", "--arg-file", "--delimiter", "--eof", "--replace", "--max-lines",
                     "--max-args", "--max-procs", "--max-chars", "--process-slot-var", "--null", "--open-tty",
                     "--interactive", "--no-run-if-empty", "--verbose", "--exit", "--show-limits")),
    "busybox": (_wrapper(), 0, frozenset()),
}
ELEVATE = frozenset({"sudo", "su", "doas", "pkexec", "chroot", "runuser"})
#: The system's own program folders. A program named by a path anywhere else
#: (``./timeout``, ``bin/ls``) is whatever the repo or the session put there.
SYSTEM_BIN = frozenset({"/bin", "/usr/bin", "/usr/local/bin", "/sbin", "/usr/sbin", "/usr/local/sbin"})
ALWAYS_DESTRUCTIVE = {
    "docker": "runs containers with access to the machine", "podman": "runs containers",
    "crontab": "schedules commands", "systemctl": "controls system services", "launchctl": "controls services",
    "service": "controls system services", "kill": "stops processes", "pkill": "stops processes",
    "killall": "stops processes", "shutdown": "stops the machine", "reboot": "restarts the machine",
    "halt": "stops the machine", "mkfs": "formats a disk", "fdisk": "edits disk partitions",
    "nc": "opens raw network connections", "ncat": "opens raw network connections",
    "netcat": "opens raw network connections", "telnet": "opens raw network connections",
    "ssh": "runs commands on another machine", "scp": "copies files to another machine",
    "sftp": "copies files to another machine", "ftp": "copies files to another machine",
    "helm": "changes a cluster", "eval": "runs text as a command",
}


# ── Interpreters ─────────────────────────────────────────────────────────────

_SHELL = _spec("o", optional="")
#: Each interpreter's options, and the flags that hand it code inline.
INTERPRETERS: dict[str, tuple[Spec, frozenset[str]]] = {
    "python": (_spec("cmWXQ"), frozenset({"-c"})), "python3": (_spec("cmWXQ"), frozenset({"-c"})),
    "node": (_spec("epr", "--eval", "--print", "--require", "--import", "--loader"),
             frozenset({"-e", "-p", "--eval", "--print"})),
    "nodejs": (_spec("epr", "--eval", "--print", "--require"), frozenset({"-e", "-p", "--eval", "--print"})),
    "bun": (_spec("er", "--eval", "--print"), frozenset({"-e", "--eval", "--print"})),
    "deno": (Spec(), frozenset()), "ruby": (_spec("eIrC"), frozenset({"-e"})),
    "perl": (_spec("eEIMm"), frozenset({"-e", "-E"})), "php": (_spec("rdcf"), frozenset({"-r"})),
    "lua": (_spec("el"), frozenset({"-e"})), "osascript": (_spec("e"), frozenset({"-e"})),
    "bash": (_SHELL, frozenset({"-c"})), "sh": (_SHELL, frozenset({"-c"})), "zsh": (_SHELL, frozenset({"-c"})),
    "dash": (_SHELL, frozenset({"-c"})), "ksh": (_SHELL, frozenset({"-c"})), "fish": (_spec("C"), frozenset({"-c"})),
    "pwsh": (Spec(), frozenset({"-c", "-C", "-Command", "-command", "-EncodedCommand", "-e", "-ec"})),
}
#: Commands that build or run the project's own code.
RUNS_REPO_CODE = frozenset({"make", "cmake", "ninja", "gradle", "gradlew", "mvn", "tox", "nox", "pytest",
                            "jest", "vitest", "mocha", "rake", "just", "task", "tsc", "webpack", "vite"})


# ── Packages ─────────────────────────────────────────────────────────────────

PACKAGE_MANAGERS = {
    "npm": {"install", "i", "add", "ci", "update", "upgrade", "remove", "rm", "uninstall", "un"},
    "pnpm": {"install", "i", "add", "update", "up", "remove", "rm"},
    "yarn": {"install", "add", "upgrade", "remove"},
    "bun": {"install", "i", "add", "update", "remove", "rm"},
    "pip": {"install", "uninstall", "download"}, "pip3": {"install", "uninstall", "download"},
    "uv": {"add", "remove", "sync", "lock", "pip"}, "poetry": {"add", "install", "remove", "update", "lock"},
    "cargo": {"add", "install", "remove", "update", "uninstall"}, "go": {"get", "install"},
    "gem": {"install", "uninstall", "update"}, "pipx": {"install", "uninstall", "upgrade"},
}
PACKAGE_SPEC = _spec("irctep", "--registry", "--index-url", "--extra-index-url", "--index", "--source", "--prefix",
                     "--target", "--root", "--cache", "--constraint", "--requirement", "--editable", "--location",
                     "--path", "--git", "--branch")
SYSTEM_PACKAGES = frozenset({"apt", "apt-get", "yum", "dnf", "pacman", "brew", "snap", "port", "apk", "zypper"})
PROJECT_RUNNERS = {"npm": {"test", "t", "run", "run-script", "start", "exec"}, "pnpm": {"test", "run", "start", "exec"},
                   "yarn": {"test", "run", "start"}, "bun": {"test", "run"},
                   "cargo": {"build", "test", "run", "check", "clippy", "bench"},
                   "go": {"build", "test", "run", "vet", "generate"}, "uv": {"run"}, "poetry": {"run"}}
DOWNLOAD_AND_RUN = frozenset({"npx", "bunx", "pnpx", "uvx"})
PUBLISH = {"npm": {"publish", "unpublish"}, "pnpm": {"publish"}, "yarn": {"publish"}, "cargo": {"publish"},
           "gem": {"push"}, "twine": {"upload"}, "poetry": {"publish"}}
OTHER_REGISTRY = frozenset({"--registry", "--index-url", "-i", "--extra-index-url", "--index", "--source"})
GLOBAL_FLAGS = frozenset({"-g", "--global"})
#: Package-manager flags naming where to install: a write there.
INSTALL_INTO = frozenset({"--prefix", "--target", "-t", "--root", "--path"})


# ── git ──────────────────────────────────────────────────────────────────────

#: git's options before the subcommand; the ones with a value take the next word.
GIT_GLOBAL_VALUED = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"})
#: The ones that change where git reads and writes, or what it runs: XO can't
#: follow them, so no grant or rule covers the command.
GIT_GLOBAL_REDIRECTS = frozenset({"-c", "--config-env", "--exec-path", "--git-dir", "--work-tree", "--namespace"})
#: The ones that change nothing about what git does to files. Any other global
#: option is unknown: it may take a value and shift which word is the
#: subcommand (git --attr-source X status …).
GIT_GLOBAL_SAFE = frozenset({"--no-pager", "-P", "-p", "--paginate", "--no-optional-locks", "--no-advice"})
GIT_READ_SUBCOMMANDS = frozenset({"status", "diff", "log", "show", "blame", "rev-parse", "ls-files", "ls-tree",
                                  "cat-file", "describe", "shortlog", "grep", "reflog", "rev-list", "whatchanged"})
GIT_SPEC = _spec("nSGLebBcmoF", "--max-count", "--skip", "--since", "--until", "--after", "--before", "--author",
                 "--committer", "--grep", "--format", "--pretty", "--date", "--abbrev", "--diff-filter", "--sort",
                 "--contains", "--merged", "--no-merged", "--points-at", "--output", "--output-directory",
                 "--message", "--source", "--pathspec-from-file", "--src-prefix", "--dst-prefix", "--prefix",
                 "--remote", "--exec", "--push-option", "--repo", "--receive-pack", "--upload-pack", "--orphan",
                 "--create", "--track", optional="UMCB")
#: Flags of read-only git subcommands known to only read; any other asks
#: (``--output``, ``--ext-diff``, ``--no-index``, ``grep -O``, …).
GIT_READ_FLAGS = frozenset({
    "-n", "-p", "-u", "-s", "-b", "-z", "-q", "-v", "-a", "-r", "-l", "-e", "-i", "-w", "-c", "-t", "-S", "-G", "-L", "-o",
    "-U", "-M", "-C", "-B", "-1", "-2", "-3", "-4", "-5", "-6", "-7", "-8", "-9", "-E", "-F", "-P", "-h", "-H", "-W",
    "--oneline", "--max-count", "--skip", "--patch", "--no-patch", "--stat", "--numstat", "--shortstat",
    "--name-only", "--name-status", "--format", "--pretty", "--graph", "--decorate", "--no-decorate", "--all",
    "--since", "--until", "--after", "--before", "--author", "--committer", "--grep", "--color", "--no-color",
    "--abbrev-commit", "--abbrev", "--follow", "--reverse", "--first-parent", "--merges", "--no-merges", "--short",
    "--branch", "--porcelain", "--untracked-files", "--ignored", "--cached", "--staged", "--word-diff", "--unified",
    "--find-renames", "--no-renames", "--raw", "--date", "--relative-date", "--minimal", "--ignore-space-change",
    "--ignore-all-space", "--diff-filter", "--check", "--summary", "--dirstat", "--exit-code", "--quiet",
    "--full-index", "--src-prefix", "--dst-prefix", "--no-prefix", "--show-email", "--line-porcelain", "--list",
    "--others", "--exclude-standard", "--deleted", "--modified", "--full-name", "--long", "--tags", "--always",
    "--show-toplevel", "--show-prefix", "--git-dir", "--is-inside-work-tree", "--abbrev-ref", "--verify",
    "--short-format", "--count", "--left-right", "--cherry-pick", "--boundary", "--simplify-by-decoration",
    "--ignore-case", "--line-number", "--files-with-matches", "--word-regexp", "--extended-regexp",
    "--fixed-strings", "--perl-regexp", "--heading", "--break", "--null", "--show-current", "--merged",
    "--no-merged", "--contains", "--sort", "--points-at", "--remotes", "--ahead-behind", "--no-ahead-behind",
    "--stat-width", "--compact-summary", "--ignore-blank-lines", "--function-context", "--full-history",
    "--topo-order", "--date-order", "--author-date-order", "--no-walk", "--cherry", "--source", "--use-mailmap",
    "--no-abbrev", "--show-signature", "--expand-tabs", "--notes", "--no-notes", "--text", "--textconv",
    "--no-textconv", "--no-ext-diff", "--get", "--get-all", "--get-regexp", "--show-origin", "--show-scope",
})
#: The local git work the default rule covers, and the flags it may use.
GIT_LOCAL_FLAGS = {
    "add": frozenset({"-A", "--all", "-u", "--update", "-v", "--verbose", "-N", "--intent-to-add",
                      "--ignore-errors", "-n", "--dry-run"}),
    "commit": frozenset({"-m", "--message", "-a", "--all", "--amend", "--no-edit", "-q", "--quiet", "-v",
                         "--verbose", "--allow-empty", "--allow-empty-message", "-s", "--signoff", "--no-verify",
                         "-n", "--author", "--date", "--no-gpg-sign"}),
    "checkout": frozenset({"-b", "-q", "--quiet"}),
    "switch": frozenset({"-c", "--create", "-q", "--quiet"}),
}
#: Each git subcommand's options naming a file it writes.
GIT_OUTPUT = {"diff": ("--output",), "log": ("--output",), "show": ("--output",), "format-patch": ("-o", "--output-directory"),
              "archive": ("-o", "--output"), "bundle": ()}
GIT_FORCE = frozenset({"-f", "--force", "--force-with-lease", "--force-if-includes", "--mirror", "--delete", "-d",
                       "--prune"})
#: The long options of git's writing subcommands XO reads; any other may be a
#: prefix of one that writes a file (git expands --outp to --output), so asks.
GIT_KNOWN_LONG = (GIT_READ_FLAGS | GIT_SPEC.long_valued | GIT_FORCE
                  | frozenset().union(*GIT_LOCAL_FLAGS.values(), *map(frozenset, GIT_OUTPUT.values()))
                  | frozenset({"--set-upstream", "--ff", "--ff-only", "--no-ff", "--squash", "--rebase", "--no-rebase",
                               "--continue", "--abort", "--skip", "--quit", "--hard", "--soft", "--mixed", "--keep",
                               "--merge", "--onto", "--autostash", "--no-commit", "--edit", "--no-edit",
                               "--dry-run", "--atomic", "--recurse-submodules", "--depth", "--unshallow", "--theirs",
                               "--ours", "--worktree", "--index", "--keep-index", "--include-untracked", "--detach",
                               "--no-track", "--force-create", "--discard-changes", "--conflict", "--patch",
                               "--verbose", "--progress", "--no-verify", "--signoff", "--prune", "--fetch"}))
THREAD_BRANCH = re.compile(r"^(refs/heads/)?xo/thread-[A-Za-z0-9._-]+$")
#: git's own short magic (":/path" is from the top; ":!" and ":^" exclude).
_PATHSPEC_SHORT = {"/": "top", "!": "exclude", "^": "exclude"}

GH_READ = {"pr": {"view", "list", "status", "diff", "checks"}, "issue": {"view", "list", "status"},
           "repo": {"view", "list"}, "run": {"view", "list", "watch"}, "release": {"view", "list"},
           "search": {"repos", "issues", "prs", "code", "commits"}}
GH_SPEC = _spec("XfFHpqt", "--method", "--field", "--raw-field", "--header", "--input", "--jq", "--template",
                "--hostname", "--preview", "--cache")

INFRA_READ = {"terraform": {"plan", "validate", "fmt", "show", "output", "providers", "version", "init"},
              "kubectl": {"get", "describe", "logs", "explain", "version", "top", "api-resources"}}


# ── Network ──────────────────────────────────────────────────────────────────

_CURL_DATA = frozenset({"-d", "--data", "--data-binary", "--data-raw", "--data-urlencode", "--data-ascii", "--json",
                        "-F", "--form", "--form-string", "-T", "--upload-file"})
_WGET_DATA = frozenset({"--post-data", "--post-file", "--body-data", "--body-file"})
#: Flags that send the request somewhere other than its URL says.
REROUTE = frozenset({"-x", "--proxy", "--preproxy", "--proxy1.0", "--connect-to", "--resolve", "--unix-socket",
                     "--abstract-unix-socket", "--socks4", "--socks4a", "--socks5", "--socks5-hostname",
                     "--doh-url", "--dns-servers", "--interface", "--haproxy-protocol"})
DOWNLOADERS = {
    "curl": {
        "spec": _spec("AbcCdDeEFHKmoPQrTuUwxXyYz", "--url", "--output", "--output-dir", "--request", "--header",
                      "--user-agent", "--referer", "--data", "--data-binary", "--data-raw", "--data-urlencode",
                      "--data-ascii", "--json", "--form", "--form-string", "--upload-file", "--cookie",
                      "--cookie-jar", "--config", "--max-time", "--connect-timeout", "--retry", "--retry-delay",
                      "--retry-max-time", "--max-redirs", "--range", "--user", "--proxy", "--preproxy",
                      "--proxy-user", "--connect-to", "--resolve", "--unix-socket", "--abstract-unix-socket",
                      "--interface", "--dns-servers", "--doh-url", "--socks4", "--socks4a", "--socks5",
                      "--socks5-hostname", "--cacert", "--capath", "--cert", "--key", "--write-out", "--dump-header",
                      "--trace", "--trace-ascii", "--stderr", "--limit-rate", "--max-filesize", "--netrc-file",
                      "--etag-save", "--etag-compare", "--hsts", "--alt-svc", "--libcurl", "--variable"),
        "data": _CURL_DATA, "settings": frozenset({"-K", "--config", "--netrc-file"}),
        "writes": frozenset({"-o", "--output", "-D", "--dump-header", "-c", "--cookie-jar", "--trace",
                             "--trace-ascii", "--stderr", "--etag-save", "--hsts", "--alt-svc", "--libcurl"}),
        "safe": frozenset({"-s", "-S", "-L", "-f", "-i", "-I", "-v", "-g", "-4", "-6", "-#", "-N", "-m", "-H", "-A",
                           "-e", "-r", "--silent", "--show-error", "--location", "--fail", "--fail-with-body",
                           "--include", "--head", "--verbose", "--globoff", "--compressed", "--http1.1", "--http2",
                           "--no-progress-meter", "--progress-bar", "--no-buffer", "--ipv4", "--ipv6", "--max-time",
                           "--connect-timeout", "--retry", "--retry-delay", "--retry-max-time", "--max-redirs",
                           "--header", "--user-agent", "--referer", "--range", "--url"}),
    },
    "wget": {
        "spec": _spec("OoaPtTUeiBwQlARDXI", "--output-document", "--output-file", "--append-output",
                      "--directory-prefix", "--tries", "--timeout", "--user-agent", "--header", "--execute",
                      "--input-file", "--base", "--post-data", "--post-file", "--body-data", "--body-file", "--method",
                      "--user", "--password", "--save-cookies", "--load-cookies", "--warc-file", "--proxy-user",
                      "--bind-address", "--ca-certificate", "--certificate", "--private-key"),
        "data": _WGET_DATA, "settings": frozenset({"-e", "--execute", "-i", "--input-file"}),
        "writes": frozenset({"-O", "--output-document", "-o", "--output-file", "-a", "--append-output",
                             "--save-cookies", "--warc-file"}),
        "safe": frozenset({"-q", "--quiet", "--no-verbose", "-v", "--verbose", "-S", "--server-response",
                           "--spider", "-t", "--tries", "-T", "--timeout", "-U", "--user-agent", "--header"}),
    },
    "http": {
        "spec": _spec("aopP", "--auth", "--output", "--print", "--pretty", "--style", "--session", "--verify",
                      "--cert", "--timeout"),
        "data": frozenset({"-f", "--form", "--raw"}), "settings": frozenset({"--session"}),
        "writes": frozenset({"-o", "--output"}),
        "safe": frozenset({"-b", "--body", "-h", "--headers", "-v", "--verbose", "--follow", "--timeout",
                           "--check-status", "--ignore-stdin", "-I", "-p", "--print", "--pretty", "--style"}),
    },
}
DOWNLOADERS["https"] = DOWNLOADERS["http"]
#: wget's two-letter short options, which a getopt reader would split.
WGET_TWO_LETTER = {"-nv": "--no-verbose", "-nc": "--no-clobber", "-nd": "--no-directories",
                   "-nH": "--no-host-directories", "-np": "--no-parent"}

MCP_READ_VERBS = frozenset({"get", "list", "read", "search", "fetch", "find", "query", "describe", "view", "show"})
MCP_WRITE_VERBS = frozenset({"send", "create", "delete", "remove", "update", "post", "write", "put", "publish",
                             "merge", "upload", "add", "set", "move", "archive", "reply", "forward", "patch",
                             "execute", "run", "invite", "share", "transfer"})
COMMS_SERVER = "xo_comms"


# ── File writers ─────────────────────────────────────────────────────────────

_TARGET_DIR = ("--target-directory", "--suffix")
#: Each file writer's options: which take a value (Spec), and every one XO
#: understands (checked against each program's manual). Any other flag is
#: unknown, so XO can't check the write and the person is asked every time.
FILE_WRITERS: dict[str, tuple[Spec, frozenset[str]]] = {
    "cp": (_spec("tS", *_TARGET_DIR), _flags(
        "abdfiHlLnPpRrsStTuvx", "--archive", "--backup", "--force", "--interactive", "--link", "--dereference",
        "--no-clobber", "--no-dereference", "--preserve", "--no-preserve", "--parents", "--recursive", "--reflink",
        "--remove-destination", "--sparse", "--strip-trailing-slashes", "--symbolic-link", "--suffix",
        "--target-directory", "--no-target-directory", "--update", "--verbose", "--one-file-system",
        "--attributes-only", "--copy-contents")),
    "mv": (_spec("tS", *_TARGET_DIR), _flags(
        "bfinStTuv", "--backup", "--force", "--interactive", "--no-clobber", "--suffix", "--target-directory",
        "--no-target-directory", "--update", "--verbose", "--strip-trailing-slashes")),
    "ln": (_spec("tS", *_TARGET_DIR), _flags(
        "bdfiLnPrsStTv", "--backup", "--force", "--interactive", "--logical", "--no-dereference", "--physical",
        "--relative", "--symbolic", "--suffix", "--target-directory", "--no-target-directory", "--verbose")),
    "install": (_spec("tSmog", *_TARGET_DIR, "--mode", "--owner", "--group"), _flags(
        "bcCdDgmopsStTv", "--backup", "--compare", "--directory", "--group", "--mode", "--owner",
        "--preserve-timestamps", "--strip", "--suffix", "--target-directory", "--no-target-directory", "--verbose")),
    "rsync": (_spec("ef", "--rsh", "--filter", "--exclude", "--include", "--exclude-from", "--include-from"), _flags(
        "avrlptgoDzhnucPqef", "--archive", "--verbose", "--recursive", "--links", "--perms", "--times", "--group",
        "--owner", "--compress", "--human-readable", "--dry-run", "--update", "--checksum", "--progress",
        "--partial", "--quiet", "--delete", "--rsh", "--filter", "--exclude", "--include", "--exclude-from",
        "--include-from")),
    "tee": (Spec(), _flags("aip", "--append", "--ignore-interrupts", "--output-error")),
    "touch": (_spec("dtr", "--date", "--reference", "--time"), _flags(
        "acdfhmrt", "--no-create", "--date", "--no-dereference", "--reference", "--time")),
    "mkdir": (_spec("m", "--mode", "--context"), _flags("mpvZ", "--mode", "--parents", "--verbose")),
    "truncate": (_spec("sr", "--size", "--reference"), _flags(
        "cors", "--no-create", "--io-blocks", "--reference", "--size")),
    "chmod": (_spec("", "--reference"), _flags(
        "cfvR", "--changes", "--silent", "--quiet", "--verbose", "--recursive", "--reference", "--preserve-root")),
    "chown": (_spec("", "--reference", "--from"), _flags(
        "cfvhRHLP", "--changes", "--silent", "--quiet", "--verbose", "--dereference", "--no-dereference",
        "--from", "--recursive", "--reference", "--preserve-root")),
    "chgrp": (_spec("", "--reference"), _flags(
        "cfvhRHLP", "--changes", "--silent", "--quiet", "--verbose", "--dereference", "--no-dereference",
        "--recursive", "--reference", "--preserve-root")),
    "dd": (Spec(), frozenset()),
    "patch": (_spec("pioDdrBYzVFgx", "--strip", "--input", "--output", "--directory", "--reject-file", "--prefix",
                    "--basename-prefix", "--suffix", "--version-control", "--fuzz", "--get", "--ifdef", "--debug",
                    "--quoting-style", "--reject-format"), _flags(
        "pioDdrBYzVFgxbceElnNRstTuZ", "--strip", "--input", "--output", "--directory", "--reject-file", "--prefix",
        "--basename-prefix", "--suffix", "--version-control", "--fuzz", "--get", "--ifdef", "--debug",
        "--quoting-style", "--reject-format", "--backup", "--backup-if-mismatch", "--no-backup-if-mismatch",
        "--context", "--ed", "--remove-empty-files", "--force", "--ignore-whitespace", "--normal", "--forward",
        "--dry-run", "--reverse", "--silent", "--quiet", "--batch", "--set-time", "--set-utc", "--unified",
        "--verbose", "--posix", "--follow-symlinks")),
}
COPIERS = frozenset({"cp", "install", "ln", "rsync", "mv"})
#: chmod's symbolic modes that look like flags (``chmod -x run.sh``).
_CHMOD_MINUS_MODE = re.compile(r"^-[rwxXst]+$")
REMOVERS: dict[str, tuple[Spec, frozenset[str]]] = {
    "rm": (Spec(), _flags("fiIrRdv", "--force", "--interactive", "--one-file-system", "--preserve-root",
                          "--recursive", "--dir", "--verbose")),
    "rmdir": (Spec(), _flags("pv", "--parents", "--verbose", "--ignore-fail-on-non-empty")),
    "unlink": (Spec(), frozenset()),
    "shred": (_spec("ns", "--iterations", "--size", "--random-source"), _flags(
        "fnsuvxz", "--force", "--iterations", "--size", "--random-source", "--remove", "--verbose", "--exact",
        "--zero")),
}
