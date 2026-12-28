"""Works out how a project is built and started: its Dockerfile, port, health path and variables."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Iterable

from app.services.launchpad.flow import flow


# ── detection ────────────────────────────────────────────────────────────────

def _read_text(path: Path, limit: int = 256 * 1024) -> str | None:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _read_json(path: Path) -> dict[str, Any] | None:
    text = _read_text(path)
    if text is None:
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def slug_name(value: str) -> str:
    """A Launchpad app name from a folder name."""
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")[:25].strip("-")
    return slug or "app"


def repo_name_for(project: Path) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", project.name).strip("-.")[:100]
    return name or "app"


def has_code(project: Path) -> bool:
    detect = flow()["detect"]
    suffixes, names, skip = set(detect["code_suffixes"]), set(detect["code_files"]), set(detect["skip_dirs"])
    budget = 4000
    stack = [(project, 0)]
    while stack:
        folder, depth = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            budget -= 1
            if budget < 0:
                return False
            if entry.is_symlink():
                continue
            if entry.is_dir():
                if depth < 3 and entry.name not in skip and not entry.name.startswith("."):
                    stack.append((Path(entry.path), depth + 1))
            elif entry.name in names or Path(entry.name).suffix.lower() in suffixes:
                return True
    return False


def _logical_lines(text: str) -> list[str]:
    lines, buffer = [], ""
    for raw in text.splitlines():
        stripped = raw.strip()
        if not buffer and (not stripped or stripped.startswith("#")):
            continue
        if stripped.endswith("\\"):
            buffer += stripped[:-1] + " "
            continue
        lines.append(buffer + stripped)
        buffer = ""
    if buffer:
        lines.append(buffer)
    return lines


def dockerfile_port(text: str) -> tuple[int | None, str | None]:
    """The final stage's EXPOSE (resolving ${VAR} from ARG/ENV), else its ENV PORT."""
    values: dict[str, str] = {}
    exposed: int | None = None
    env_port: int | None = None
    for line in _logical_lines(text):
        word, _, rest = line.partition(" ")
        word = word.upper()
        if word == "FROM":
            values, exposed, env_port = {}, None, None
        elif word in ("ARG", "ENV"):
            pairs = re.findall(r'([A-Za-z_][A-Za-z0-9_]*)=("[^"]*"|\S+)', rest)
            if not pairs and word == "ENV":
                parts = rest.split(None, 1)
                pairs = [(parts[0], parts[1])] if len(parts) == 2 else []
            for key, value in pairs:
                values[key] = value.strip('"')
                if key == "PORT" and word == "ENV" and value.strip('"').isdigit():
                    env_port = int(value.strip('"'))
        elif word == "EXPOSE" and exposed is None:
            for token in rest.split():
                token = token.split("/", 1)[0]
                var = re.fullmatch(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)(?::-([0-9]+))?\}?", token)
                if var:
                    token = values.get(var.group(1)) or var.group(2) or ""
                if token.isdigit() and 1 <= int(token) <= 65535:
                    exposed = int(token)
                    break
    if exposed is not None:
        return exposed, "Dockerfile EXPOSE"
    if env_port is not None and 1 <= env_port <= 65535:
        return env_port, "Dockerfile ENV PORT"
    return None, None


_PORT_PATTERNS = (
    re.compile(r"\.listen\(\s*(\d{2,5})\b"),
    re.compile(r"\bPORT\b[^\n]{0,40}?(?:\|\||\?\?|\bor\b|,)\s*['\"]?(\d{2,5})\b"),
    re.compile(r"\bport\s*[:=]\s*(\d{2,5})\b"),
)


def _port_in(text: str) -> int | None:
    for pattern in _PORT_PATTERNS:
        match = pattern.search(text)
        if match and 1 <= int(match.group(1)) <= 65535:
            return int(match.group(1))
    return None


def _port_in_command(command: str) -> int | None:
    match = re.search(r"(?:--port[= ]|-p\s+|--bind[= ]\S*:|-b\s+\S*:|PORT=)(\d{2,5})\b", command)
    return int(match.group(1)) if match and 1 <= int(match.group(1)) <= 65535 else None


def _health_in(texts: Iterable[str]) -> str | None:
    joined = "\n".join(texts)
    for path in flow()["detect"]["health_paths"]:
        if re.search(r"""['"`]""" + re.escape(path) + r"""['"`]""", joined):
            return path
    return None


def _node_version(project: Path, pkg: dict[str, Any]) -> str:
    engines = (pkg.get("engines") or {}).get("node") if isinstance(pkg.get("engines"), dict) else None
    for source in (engines, _read_text(project / ".nvmrc"), _read_text(project / ".node-version")):
        if isinstance(source, str):
            match = re.search(r"(\d{2})", source)
            if match and 18 <= int(match.group(1)) <= 40:
                return match.group(1)
    return flow()["detect"]["default_node"]


def _python_version(project: Path) -> str:
    for name, pattern in ((".python-version", r"(3\.\d{1,2})"), ("runtime.txt", r"python-(3\.\d{1,2})")):
        text = _read_text(project / name)
        match = re.search(pattern, text or "")
        if match:
            return match.group(1)
    return flow()["detect"]["default_python"]


def _node_plan(project: Path, pkg: dict[str, Any]) -> dict[str, Any]:
    scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), dict) else {}
    deps: dict[str, Any] = {}
    for key in ("dependencies", "devDependencies"):
        if isinstance(pkg.get(key), dict):
            deps.update(pkg[key])
    if (project / "pnpm-lock.yaml").is_file():
        manager, lock, install = "pnpm", "pnpm-lock.yaml", "corepack enable && pnpm install --frozen-lockfile"
    elif (project / "yarn.lock").is_file():
        immutable = "--immutable" if (project / ".yarnrc.yml").is_file() else "--frozen-lockfile"
        manager, lock, install = "yarn", "yarn.lock", f"corepack enable && yarn install {immutable}"
    elif (project / "package-lock.json").is_file():
        manager, lock, install = "npm", "package-lock.json", "npm ci"
    else:
        manager, lock, install = "npm", None, "npm install"
    manifests = " ".join(["package.json", *([lock] if lock else [])])
    run_build = f"{manager} run build" if manager != "yarn" else "yarn build"
    start = scripts.get("start") if isinstance(scripts.get("start"), str) else None
    build = scripts.get("build") if isinstance(scripts.get("build"), str) else None
    values = {"node": _node_version(project, pkg), "manifests": manifests, "install": install}
    dev_server = bool(start) and re.search(r"\b(vite|react-scripts start|webpack(-dev-server| serve)|ng serve)\b", start)
    if "next" in deps and build and start:
        port = _port_in_command(start) or 3000
        return {"template": "node", "stack": "node", "port": port, "port_source": "Next.js", "confident": True,
                "values": {**values, "build": run_build, "start": json.dumps([manager, "start"])}}
    if start and not dev_server:
        texts = [t for t in (_read_text(project / f) for f in _node_entries(project, pkg)) if t]
        port = _port_in_command(start)
        source = "package.json start script" if port else None
        if port is None:
            port = next((p for p in (_port_in(t) for t in texts) if p), None)
            source = "the server code" if port else None
        return {"template": "node", "stack": "node", "port": port or 3000,
                "port_source": source or "default (the app should read $PORT)", "confident": False,
                "health": _health_in(texts),
                "values": {**values, "build": run_build if build else "", "start": json.dumps([manager, "start"])}}
    if build and ("vite" in deps or "react-scripts" in deps):
        out = "dist" if "vite" in deps else "build"
        return {"template": "node-static", "stack": "node", "port": 80, "port_source": "nginx", "confident": True,
                "values": {**values, "build": run_build, "out": out}}
    reason = ("package.json has no start script, so how to run the app is not clear" if not start
              else "package.json's start script runs a development server, not a production one")
    return {"reason": reason}


def _node_entries(project: Path, pkg: dict[str, Any]) -> list[str]:
    entries = list(flow()["detect"]["node_entries"])
    main = pkg.get("main")
    if isinstance(main, str) and ".." not in main and not main.startswith("/"):
        entries.insert(0, main)
    return [e for e in entries if (project / e).is_file()]


def _python_plan(project: Path) -> dict[str, Any]:
    requirements = (_read_text(project / "requirements.txt") or "").lower()
    texts = {name: _read_text(project / name) for name in flow()["detect"]["python_entries"]}
    texts = {name: text for name, text in texts.items() if text}
    values = {"python": _python_version(project)}
    procfile = _read_text(project / "Procfile") or ""
    web = re.search(r"^web:\s*(.+)$", procfile, re.MULTILINE)
    health = _health_in(texts.values())
    if web:
        command = web.group(1).strip()
        port = _port_in_command(command)
        return {"template": "python", "stack": "python", "port": port or 8000,
                "port_source": "Procfile" if port else "default (the Procfile reads $PORT)",
                "confident": bool(port) or "$PORT" in command or "${PORT" in command, "health": health,
                "values": {**values, "start": json.dumps(["sh", "-c", command])}}
    for name, text in texts.items():
        module = name[:-3]
        fastapi = re.search(r"^(\w+)\s*=\s*FastAPI\(", text, re.MULTILINE)
        if fastapi and re.search(r"^uvicorn\b", requirements, re.MULTILINE):
            target = f"{module}:{fastapi.group(1)}"
            return {"template": "python", "stack": "python", "port": 8000, "port_source": "FastAPI (uvicorn)",
                    "confident": True, "health": health,
                    "values": {**values, "start": json.dumps(["uvicorn", target, "--host", "0.0.0.0", "--port",
                                                              "{{port}}"])}}
        flask = re.search(r"^(\w+)\s*=\s*Flask\(", text, re.MULTILINE)
        if flask and re.search(r"^gunicorn\b", requirements, re.MULTILINE):
            target = f"{module}:{flask.group(1)}"
            return {"template": "python", "stack": "python", "port": 8000, "port_source": "Flask (gunicorn)",
                    "confident": True, "health": health,
                    "values": {**values, "start": json.dumps(["gunicorn", "--bind", "0.0.0.0:{{port}}", target])}}
    return {"reason": "requirements.txt is there, but no Procfile web command, FastAPI app with uvicorn or "
                      "Flask app with gunicorn says how to start the app"}


def render_template(name: str, values: dict[str, str]) -> str:
    """A flow.json Dockerfile template with ``{{key}}`` filled in. A line
    whose placeholder is empty is left out (an optional build step)."""
    lines = []
    for line in flow()["templates"][name]["dockerfile"]:
        if any(values.get(k) == "" for k in re.findall(r"\{\{(\w+)\}\}", line)):
            continue
        for _pass in range(3):                  # a value may hold {{port}} itself (a start command)
            keys = re.findall(r"\{\{(\w+)\}\}", line)
            if not keys:
                break
            for key in keys:
                if key not in values:
                    raise KeyError(f"template {name} needs {key}")
                line = line.replace("{{" + key + "}}", values[key])
        lines.append(line)
    return "\n".join(lines).rstrip("\n") + "\n"


def detect_build(project: Path) -> dict[str, Any]:
    """How the project builds: its Dockerfile, or a template for a known stack."""
    reasons: list[str] = []
    dockerfile = _read_text(project / "Dockerfile")
    pkg = _read_json(project / "package.json")
    build: dict[str, Any] = {"dockerfile": None, "stack": None, "template": None, "port": None,
                             "port_source": None, "port_confident": False, "health_path": None,
                             "dockerfile_preview": None}
    if dockerfile is None and os.path.lexists(project / "Dockerfile"):
        # A link, a folder, an unreadable or a very large file: the person's,
        # and a template written over it would replace what it points to.
        build["reasons"] = ["the Dockerfile is a link, a folder or larger than 256 KB, so the script can't "
                            "read it and won't replace it"]
        return build
    if dockerfile is not None:
        port, source = dockerfile_port(dockerfile)
        build.update(dockerfile="Dockerfile", stack="docker", port=port, port_source=source,
                     port_confident=port is not None)
        texts = [t for t in (_read_text(project / f) for f in _node_entries(project, pkg or {})) if t]
        if pkg:
            if port is None:
                plan = _node_plan(project, pkg)
                if plan.get("port") and plan.get("port_source", "").startswith(("package.json", "the server", "Next")):
                    build.update(port=plan["port"], port_source=plan["port_source"])
        texts += [t for t in (_read_text(project / f) for f in flow()["detect"]["python_entries"]) if t]
        if build["port"] is None:
            port = next((p for p in (_port_in(t) for t in texts) if p), None)
            if port:
                build.update(port=port, port_source="the server code")
        build["health_path"] = _health_in(texts)
        return build
    compose = [n for n in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml")
               if (project / n).is_file()]
    nested = sorted(str(p.relative_to(project)) for p in project.glob("*/Dockerfile")
                    if not any(part.startswith(".") or part == "node_modules" for part in p.relative_to(project).parts))
    plan: dict[str, Any] = {}
    if pkg is not None:
        if isinstance(pkg.get("workspaces"), (list, dict)):
            plan = {"reason": "package.json declares workspaces: a monorepo needs choosing which app to deploy"}
        else:
            plan = _node_plan(project, pkg)
    elif (project / "requirements.txt").is_file():
        plan = _python_plan(project)
    elif (project / "index.html").is_file():
        servers = sorted({p.name for p in project.glob("*.py")}
                         | {f for f in ("go.mod", "Cargo.toml", "Gemfile", "composer.json", "pom.xml", "build.gradle",
                                        "pyproject.toml", "server.js", "server.mjs", "app.js")
                            if (project / f).is_file()})
        if servers:
            plan = {"reason": f"index.html sits beside server code ({', '.join(servers[:3])}), so serving the folder "
                              "as a static site may not be what it needs"}
        else:
            plan = {"template": "static", "stack": "static", "port": 80, "port_source": "nginx", "confident": True,
                    "values": {}}
    else:
        plan = {"reason": "no Dockerfile, and the project is not a stack the script knows how to containerise "
                          "(a static site, a Node app with a start script, a Python web app)"}
    if plan.get("template"):
        build.update(stack=plan["stack"], template=plan["template"], port=plan["port"],
                     port_source=plan["port_source"], port_confident=plan["confident"],
                     health_path=plan.get("health"))
        build["_values"] = plan["values"]
        build["dockerfile_preview"] = render_template(plan["template"], {**plan["values"], "port": str(plan["port"])})
    else:
        reasons.append(plan.get("reason", "the project's build is not clear"))
    if compose:
        reasons.append(f"{compose[0]} describes several services; Launchpad runs one container")
    if nested:
        reasons.append("the Dockerfiles are in sub-folders (" + ", ".join(nested[:3]) + "), not at the root")
    build["reasons"] = reasons
    return build


_PLACEHOLDER = re.compile(r"your|change|replace|example|xxx|<|>|\.\.\.|todo", re.IGNORECASE)


def env_names(project: Path) -> list[dict[str, Any]]:
    """Variable names from the committed example env files. A non-sensitive
    name keeps its example value as ``default`` unless it is a placeholder;
    a sensitive one never carries a value."""
    detect = flow()["detect"]
    sensitive = re.compile(detect["sensitive"], re.IGNORECASE)
    found: dict[str, dict[str, Any]] = {}
    for name in detect["env_files"]:
        text = _read_text(project / name)
        for line in (text or "").splitlines():
            match = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$", line)
            if match and match.group(1) not in found:
                key = match.group(1)
                secret = bool(sensitive.search(key))
                value = match.group(2).split(" #", 1)[0].strip().strip("'\"")
                item = {"name": key, "sensitive": secret, "source": name}
                if not secret and value and len(value) <= 200 and not _PLACEHOLDER.search(value):
                    item["default"] = value
                found[key] = item
    return list(found.values())


def is_sensitive(name: str) -> bool:
    return bool(re.search(flow()["detect"]["sensitive"], name, re.IGNORECASE))
