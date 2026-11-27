"""Paths, .env loading and the validated spec for this fleet."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from fleetkit.spec import SpecError, validate_spec

ROOT = Path(__file__).resolve().parent.parent
PLACEHOLDER = re.compile(r"^(paste|your|<|changeme|xxx)", re.I)
ENV_REF = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}")


def load_dotenv(path: Path = ROOT / ".env") -> None:
    """KEY=VALUE lines from .env into os.environ (real environment variables win; placeholders skipped)."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        val = val.strip().strip("'\"")
        if key and val and not PLACEHOLDER.match(val) and key not in os.environ:
            os.environ[key] = val


def expand_env(value: str) -> str:
    """Replace ${NAME} with the environment variable (empty if unset)."""
    return ENV_REF.sub(lambda m: os.environ.get(m.group(1), ""), value)


def offline() -> bool:
    return os.environ.get("FLEET_OFFLINE") == "1"


def port_offset() -> int:
    try:
        return int(os.environ.get("FLEET_PORT_OFFSET", "0"))
    except ValueError:
        return 0


def data_dir() -> Path:
    d = Path(os.environ.get("FLEET_DATA_DIR") or (ROOT / "data"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def spec_path() -> Path:
    return Path(os.environ.get("FLEET_SPEC") or (ROOT / "fleet.json"))


def load_spec() -> dict:
    """The validated spec with runtime fields: worker['url'], fakeworld url, offline server swap."""
    load_dotenv()
    path = spec_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise SpecError(f"{path} not found")
    except ValueError as exc:
        raise SpecError(f"{path} is not valid JSON: {exc}")
    spec = validate_spec(raw)
    if os.environ.get("FLEET_LLM_BASE_URL"):           # switch model/provider without editing fleet.json
        spec["llm"]["base_url"] = os.environ["FLEET_LLM_BASE_URL"].rstrip("/")
    if os.environ.get("FLEET_LLM_MODEL"):
        spec["llm"]["model"] = os.environ["FLEET_LLM_MODEL"]
    off = port_offset()
    for w in spec["workers"]:
        w["port"] += off
        w["url"] = f"http://127.0.0.1:{w['port']}"
    spec["fakeworld_port"] += off
    fake_url = f"http://127.0.0.1:{spec['fakeworld_port']}/mcp"
    servers = []
    for s in spec["mcp_servers"]:
        if s.get("fake"):
            s = dict(s, url=fake_url, transport="http", headers={})
        servers.append(s)
    if offline():
        # every tool is served by the offline fake world, whatever the real servers are
        servers = [{"name": "world", "transport": "http", "url": fake_url, "headers": {}, "fake": True}]
    spec["mcp_servers"] = servers
    spec["uses_fakeworld"] = any(s.get("fake") for s in servers)
    return spec


def worker(spec: dict, worker_id: str) -> dict:
    for w in spec["workers"]:
        if w["id"] == worker_id:
            return w
    raise SpecError(f"no worker '{worker_id}' in fleet.json")
