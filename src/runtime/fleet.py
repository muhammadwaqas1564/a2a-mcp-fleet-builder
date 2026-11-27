#!/usr/bin/env python3
"""Command line for this multi-agent fleet (standard library only, Python 3.9+).

  python fleet.py doctor                  check setup
  python fleet.py selftest                offline tests incl. crash-and-resume (about 1 minute)
  python fleet.py up [--offline]          start the agents in the background
  python fleet.py run "your task"         run a job through the fleet (prints the answer)
  python fleet.py status                  processes, agents and recent jobs
  python fleet.py jobs | show <job_id>    job history and step-by-step detail
  python fleet.py resume <job_id|--last>  continue an interrupted job (nothing is repeated)
  python fleet.py cards | tools           Agent Cards / MCP tools per agent
  python fleet.py logs [-n 40] [--errors] recent events
  python fleet.py down                    stop the agents
  python fleet.py reset --yes             delete local job data (agents must be stopped)
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

if sys.version_info < (3, 9):
    sys.exit("Python 3.9 or newer is required.")

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from fleetkit import a2a, config, launcher  # noqa: E402
from fleetkit.log import say  # noqa: E402
from fleetkit.spec import SpecError  # noqa: E402

RUN = ROOT / "run"
STATE = RUN / "state.json"


def read_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_state(st: dict) -> None:
    RUN.mkdir(exist_ok=True)
    STATE.write_text(json.dumps(st, indent=2), encoding="utf-8")


def mode_data_dir(offline: bool) -> Path:
    return ROOT / "data" / ("offline" if offline else "live")


def use_state_env(st: dict) -> None:
    """Point this process at the data dir / mode of the running fleet."""
    import os
    offline = st.get("offline", False)
    os.environ["FLEET_DATA_DIR"] = str(mode_data_dir(offline))
    if offline:
        os.environ["FLEET_OFFLINE"] = "1"
    else:
        os.environ.pop("FLEET_OFFLINE", None)


def load_spec_or_exit() -> dict:
    try:
        return config.load_spec()
    except SpecError as exc:
        say(f"fleet.json problem: {exc}")
        raise SystemExit(2)


def running(st: dict) -> dict:
    return {n: p for n, p in (st.get("pids") or {}).items() if launcher.alive(p)}


# --------------------------------------------------------------------- commands
def cmd_doctor(a) -> int:
    ok = True
    say(f"[ok] Python {sys.version.split()[0]}")
    try:
        spec = config.load_spec()
        say(f"[ok] fleet.json valid: '{spec['name']}', {len(spec['workers'])} agent(s), "
            f"pipeline {' -> '.join(spec['pipeline'])}")
    except SpecError as exc:
        say(f"[!!] fleet.json: {exc}")
        return 1
    st = read_state()
    alive = running(st)
    for w in spec["workers"]:
        if w["id"] in alive:
            say(f"[ok] port {w['port']} used by this fleet's {w['id']}")
        elif launcher.port_busy(w["port"]):
            say(f"[!!] port {w['port']} ({w['id']}) is used by another program: change 'port' in fleet.json")
            ok = False
        else:
            say(f"[ok] port {w['port']} free for {w['id']}")
    import os
    key_env = spec["llm"]["api_key_env"]
    if os.environ.get(key_env):
        say(f"[ok] {key_env} is set (live mode can call {spec['llm']['model']})")
    else:
        say(f"[--] {key_env} not set: offline mode works; for live mode put it in .env")
    real = [s for s in spec["mcp_servers"] if not s.get("fake")]
    for s in real:
        if s["transport"] == "stdio":
            found = shutil.which(s["command"][0])
            say(f"[{'ok' if found else '!!'}] MCP '{s['name']}' (stdio): command '{s['command'][0]}' "
                f"{'found' if found else 'NOT found on PATH'}")
            ok = ok and bool(found)
        else:
            say(f"[--] MCP '{s['name']}' (http) at {s['url']} - checked when the agents start")
    if spec["uses_fakeworld"]:
        say(f"[ok] offline fake world MCP server on port {spec['fakeworld_port']}")
    return 0 if ok else 1


def cmd_selftest(a) -> int:
    args = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v" if a.verbose else "-q"]
    say("running offline tests (agents, A2A, MCP, review loop, crash-and-resume)...")
    r = subprocess.run(args, cwd=str(ROOT))
    say("SELFTEST PASS" if r.returncode == 0 else "SELFTEST FAIL")
    return r.returncode


def cmd_up(a) -> int:
    st = read_state()
    if running(st):
        say(f"already running ({', '.join(running(st))}). Use: python fleet.py down")
        return 1
    import os
    if a.offline:
        os.environ["FLEET_OFFLINE"] = "1"
    spec = load_spec_or_exit()
    busy = [f"{w['id']}:{w['port']}" for w in spec["workers"] if launcher.port_busy(w["port"])]
    if spec["uses_fakeworld"] and launcher.port_busy(spec["fakeworld_port"]):
        busy.append(f"fakeworld:{spec['fakeworld_port']}")
    if busy:
        say(f"ports in use: {', '.join(busy)}. Stop the other program or change the ports in fleet.json")
        return 1
    if not a.offline and not os.environ.get(spec["llm"]["api_key_env"]) and not \
            spec["llm"]["base_url"].startswith(("http://127.0.0.1", "http://localhost")):
        say(f"{spec['llm']['api_key_env']} is not set. Put it in .env, or try: python fleet.py up --offline")
        return 1
    data = mode_data_dir(a.offline)
    pids = launcher.start_fleet(spec, a.offline, data, RUN)
    write_state({"pids": pids, "offline": a.offline, "started": time.time()})
    problems = launcher.wait_ready(spec, pids, RUN)
    if problems:
        say("start-up failed:\n  " + "\n  ".join(problems))
        launcher.stop_all(pids)
        write_state({})
        return 1
    say(f"fleet '{spec['name']}' is up ({'OFFLINE: fake LLM + fake world' if a.offline else 'LIVE: ' + spec['llm']['model']})")
    for w in spec["workers"]:
        say(f"  {w['id']:<14} {w['url']}  skill={w['skill']['id']}  tools={','.join(w['tools']) or '-'}")
    if "fakeworld" in pids:
        say(f"  {'fakeworld':<14} http://127.0.0.1:{spec['fakeworld_port']}/mcp  (offline MCP tools)")
    say('next: python fleet.py run "your task"')
    return 0


def cmd_down(a) -> int:
    st = read_state()
    pids = st.get("pids") or {}
    if not running(st):
        say("nothing running")
        write_state({})
        return 0
    launcher.stop_all(pids)
    write_state({})
    say("stopped. Job memory is kept in data/.")
    return 0


def _coordinator(st):
    use_state_env(st)
    from fleetkit.coordinator import Coordinator
    return Coordinator(load_spec_or_exit())


def _print_job(job) -> None:
    final = json.loads(job["final_json"]) if job.get("final_json") else {}
    say(f"\n=== {job['job_id']}: {job['status']} ===")
    if final.get("approved") is not None:
        say(f"review: {'approved' if final['approved'] else 'NOT approved'} after "
            f"{final.get('revision_rounds', 0)} revision round(s)")
    if final.get("note"):
        say(f"NOTE: {final['note']}")
    say("\n" + (final.get("answer") or "(no answer)"))
    report = config.data_dir() / "jobs" / f"{job['job_id']}.md"
    if report.exists():
        say(f"\nreport: {report}")


def cmd_run(a) -> int:
    st = read_state()
    if not running(st):
        say("the fleet is not running. Start it first: python fleet.py up   (or: python fleet.py up --offline)")
        return 1
    from fleetkit.coordinator import FleetDown, JobPaused
    coord = _coordinator(st)
    try:
        job = coord.run(a.task)
    except FleetDown as exc:
        say(str(exc))
        return 1
    except JobPaused as exc:
        say(f"job paused: {exc}")
        return 1
    _print_job(job)
    return 0


def cmd_resume(a) -> int:
    st = read_state()
    if not running(st):
        say("the fleet is not running. Start it first: python fleet.py up")
        return 1
    from fleetkit.coordinator import FleetDown, JobPaused
    coord = _coordinator(st)
    job_id = a.job_id
    if a.last or not job_id:
        jobs = [j for j in coord.store.jobs(50) if j["status"] != "completed"]
        if not jobs:
            say("no unfinished job")
            return 0
        job_id = jobs[0]["job_id"]
    try:
        job = coord.resume(job_id)
    except (FleetDown, JobPaused) as exc:
        say(str(exc))
        return 1
    _print_job(job)
    return 0


def cmd_status(a) -> int:
    st = read_state()
    spec = load_spec_or_exit()
    alive = running(st)
    say(f"fleet '{spec['name']}' - {'running' if alive else 'stopped'}"
        + (f" ({'offline' if st.get('offline') else 'live'})" if alive else ""))
    for w in spec["workers"]:
        card = "-"
        if w["id"] in alive:
            try:
                c = launcher.get_json(w["url"] + a2a.CARD_PATH)
                card = f"A2A up ({c.get('name')}, skills: {', '.join(s['id'] for s in c.get('skills', []))})"
            except Exception:
                card = "A2A not answering"
        say(f"  {w['id']:<14} {'running' if w['id'] in alive else 'stopped':<8} {card}")
    if "fakeworld" in (st.get("pids") or {}):
        say(f"  {'fakeworld':<14} {'running' if 'fakeworld' in alive else 'stopped'}")
    use_state_env(st)
    from fleetkit.store import CoordinatorStore
    db = config.data_dir() / "coordinator.sqlite3"
    if db.exists():
        jobs = CoordinatorStore(db).jobs(5)
        if jobs:
            say("recent jobs:")
            for j in jobs:
                say(f"  {j['job_id']}  {j['status']:<10} {j['input'][:60]}")
    return 0


def cmd_jobs(a) -> int:
    use_state_env(read_state())
    from fleetkit.store import CoordinatorStore
    for j in CoordinatorStore(config.data_dir() / "coordinator.sqlite3").jobs(a.n):
        say(f"{j['job_id']}  {j['status']:<10} {time.strftime('%Y-%m-%d %H:%M', time.localtime(j['created']))}  "
            f"{j['input'][:70]}")
    return 0


def cmd_show(a) -> int:
    use_state_env(read_state())
    from fleetkit.store import CoordinatorStore
    store = CoordinatorStore(config.data_dir() / "coordinator.sqlite3")
    job = store.job(a.job_id)
    if not job:
        say(f"no job {a.job_id} (in {config.data_dir()})")
        return 1
    say(f"{job['job_id']}  status={job['status']}  input={job['input'][:100]}")
    if job.get("error"):
        say(f"last error: {job['error']}")
    for s in store.steps(a.job_id):
        out = json.loads(s["output_json"]) if s["output_json"] else {}
        extra = f" verdict={out.get('verdict')}" if isinstance(out, dict) and out.get("verdict") else ""
        say(f"  step {s['step_no']:<2} {s['worker']:<12} round={s['round']} {s['status']:<11}{extra}"
            + (f"  error={s['error'][:80]}" if s.get("error") else ""))
    if job["status"] == "completed":
        _print_job(job)
    return 0


def cmd_cards(a) -> int:
    spec = load_spec_or_exit()
    for w in spec["workers"]:
        try:
            card = launcher.get_json(w["url"] + a2a.CARD_PATH)
        except Exception:
            say(f"{w['id']}: not reachable at {w['url']} (python fleet.py up)")
            continue
        say(json.dumps(card, indent=2))
    return 0


def cmd_tools(a) -> int:
    st = read_state()
    use_state_env(st)
    spec = load_spec_or_exit()
    from fleetkit.mcp import MCPError, ToolBox
    box = ToolBox(spec["mcp_servers"], timeout=20)
    try:
        index = box.tools()
    except MCPError as exc:
        say(f"MCP problem: {exc}")
        return 1
    finally:
        box.close()
    say(f"MCP tools available: {', '.join(sorted(index)) or 'none'}")
    for w in spec["workers"]:
        missing = [t for t in w["tools"] if t not in index]
        say(f"  {w['id']:<14} uses {', '.join(w['tools']) or '-'}" + (f"   MISSING: {', '.join(missing)}" if missing else ""))
    return 0


def cmd_logs(a) -> int:
    use_state_env(read_state())
    path = config.data_dir() / "events.jsonl"
    if not path.exists():
        say("no events yet")
        return 0
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    out = []
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if a.errors and not any(k in e["kind"] for k in ("fail", "paused", "error", "diverged", "crash")):
            continue
        rest = " ".join(f"{k}={str(v)[:70]}" for k, v in e.items() if k not in ("t", "kind"))
        out.append(f"{time.strftime('%H:%M:%S', time.localtime(e['t']))} {e['kind']:<18} {rest}")
    for line in out[-a.n:]:
        say(line)
    return 0


def cmd_reset(a) -> int:
    if running(read_state()):
        say("stop the fleet first: python fleet.py down")
        return 1
    if not a.yes:
        say("this deletes data/ (all job history). Re-run with --yes to confirm")
        return 1
    shutil.rmtree(ROOT / "data", ignore_errors=True)
    shutil.rmtree(RUN, ignore_errors=True)
    say("data/ and run/ deleted")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="fleet.py", description="Run and inspect this A2A + MCP agent fleet")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor")
    p = sub.add_parser("selftest")
    p.add_argument("-v", "--verbose", action="store_true")
    p = sub.add_parser("up")
    p.add_argument("--offline", action="store_true", help="fake LLM + fake world: no keys, no internet")
    sub.add_parser("down")
    p = sub.add_parser("run")
    p.add_argument("task")
    p = sub.add_parser("resume")
    p.add_argument("job_id", nargs="?")
    p.add_argument("--last", action="store_true")
    sub.add_parser("status")
    p = sub.add_parser("jobs")
    p.add_argument("-n", type=int, default=20)
    p = sub.add_parser("show")
    p.add_argument("job_id")
    sub.add_parser("cards")
    sub.add_parser("tools")
    p = sub.add_parser("logs")
    p.add_argument("-n", type=int, default=40)
    p.add_argument("--errors", action="store_true")
    p = sub.add_parser("reset")
    p.add_argument("--yes", action="store_true")
    a = ap.parse_args(argv)
    return {"doctor": cmd_doctor, "selftest": cmd_selftest, "up": cmd_up, "down": cmd_down, "run": cmd_run,
            "resume": cmd_resume, "status": cmd_status, "jobs": cmd_jobs, "show": cmd_show, "cards": cmd_cards,
            "tools": cmd_tools, "logs": cmd_logs, "reset": cmd_reset}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
