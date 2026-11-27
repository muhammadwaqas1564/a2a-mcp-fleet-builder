"""The coordinator: runs a job through the fleet over A2A.

- discovers every worker through its Agent Card and checks it offers the expected skill
- follows the pipeline in fleet.json, including the review loop (reviewer -> reviser -> reviewer)
- gives every step a stable task_key (job:step:worker) and stores it before sending, so a job
  interrupted at any point resumes where it stopped and no worker ever runs the same step twice
"""
from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime

from fleetkit import a2a, config
from fleetkit.log import event
from fleetkit.store import CoordinatorStore


class FleetDown(Exception):
    pass


class JobPaused(Exception):
    """The job stopped part-way (a worker was unreachable or a step failed). `resume` continues it."""


class _Next(Exception):
    pass


def output_text(out) -> str:
    if out is None:
        return ""
    if isinstance(out, dict):
        if isinstance(out.get("text"), str):
            return out["text"]
        return json.dumps(out, ensure_ascii=False)
    return str(out)


def plan_next(spec: dict, steps: list):
    """Pure planning: given the completed steps (in order), return the next (worker, round) or None
    when the job is done. The same steps always give the same answer, which makes resume exact."""
    review = spec.get("review")
    it = iter(steps)

    def take(worker, rnd):
        s = next(it, None)
        if s is None:
            raise _Next((worker, rnd))
        if s["worker"] != worker:
            raise RuntimeError(f"stored step {s['step_no']} is for '{s['worker']}' but the plan expects '{worker}' "
                               "(did fleet.json change during this job? start a new job)")
        return json.loads(s["output_json"]) if s.get("output_json") else None

    try:
        for wid in spec["pipeline"]:
            if review and wid == review["reviewer"]:
                rnd = 0
                out = take(wid, 0)
                while _verdict(out) == "revise" and rnd < review["max_rounds"]:
                    rnd += 1
                    take(review["reviser"], rnd)
                    out = take(wid, rnd)
            else:
                take(wid, 0)
        return None
    except _Next as n:
        return n.args[0]


def _verdict(out) -> str:
    v = str((out or {}).get("verdict", "")).lower() if isinstance(out, dict) else ""
    return v if v in ("approve", "revise") else "revise"


class Coordinator:
    def __init__(self, spec: dict):
        self.spec = spec
        self.store = CoordinatorStore(config.data_dir() / "coordinator.sqlite3")
        timeout = spec["coordinator"]["timeout_s"]
        self.clients = {w["id"]: a2a.A2AClient(w["url"], timeout) for w in spec["workers"]}
        self.timeout = timeout
        exit_after = os.environ.get("FLEET_COORD_EXIT_AFTER", "")
        self._exit_after = int(exit_after) if exit_after.isdigit() else None

    # ------------------------------------------------------------------ discovery
    def discover(self) -> dict:
        cards, down = {}, []
        for w in self.spec["workers"]:
            try:
                card = self.clients[w["id"]].card()
            except a2a.A2AUnavailable as exc:
                down.append(f"{w['id']} ({exc})")
                continue
            skills = {s.get("id") for s in card.get("skills") or []}
            if w["skill"]["id"] not in skills:
                raise FleetDown(f"agent at {w['url']} does not offer skill '{w['skill']['id']}' "
                                f"(it offers {', '.join(sorted(s for s in skills if s)) or 'nothing'}); "
                                "another program may be using that port")
            cards[w["id"]] = card
        if down:
            raise FleetDown("worker(s) not reachable: " + "; ".join(down) + ". Start them with: python fleet.py up")
        return cards

    # ------------------------------------------------------------------ jobs
    def new_job(self, text: str) -> str:
        job_id = datetime.now().strftime("job-%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
        self.store.create_job(job_id, text)
        event("job.created", job_id=job_id, input=text[:200])
        return job_id

    def run(self, text: str) -> dict:
        self.discover()
        return self.drive(self.new_job(text))

    def resume(self, job_id: str) -> dict:
        job = self.store.job(job_id)
        if not job:
            raise JobPaused(f"no job {job_id}")
        if job["status"] == "completed":
            return job
        self.discover()
        self.store.set_job(job_id, "running")
        event("job.resumed", job_id=job_id)
        return self.drive(job_id)

    def drive(self, job_id: str) -> dict:
        job = self.store.job(job_id)
        while True:
            steps = self.store.steps(job_id)
            open_step = next((s for s in steps if s["status"] != "completed"), None)
            if open_step:
                self._execute(job, open_step, steps)
                continue
            nxt = plan_next(self.spec, steps)
            if nxt is None:
                return self._finish(job, steps)
            worker, rnd = nxt
            step_no = len(steps) + 1
            self.store.add_step(job_id, step_no, worker, rnd, f"{job_id}:{step_no}:{worker}")

    def _payload(self, job, step, steps) -> dict:
        previous, feedback = {}, None
        for s in steps:
            if s["step_no"] >= step["step_no"] or s["status"] != "completed":
                continue
            out = json.loads(s["output_json"]) if s["output_json"] else None
            previous[s["worker"]] = output_text(out)
            review = self.spec.get("review")
            if review and s["worker"] == review["reviewer"]:
                feedback = (out or {}).get("feedback") if isinstance(out, dict) else None
        review = self.spec.get("review")
        if not (review and step["worker"] == review["reviser"] and step["round"] > 0):
            feedback = None
        if review and step["worker"] == review["reviewer"]:
            previous.pop(review["reviewer"], None)   # the reviewer judges the latest draft, not its own past notes
        return {"task_key": step["task_key"], "job_id": job["job_id"], "step": step["step_no"],
                "round": step["round"], "input": job["input"], "objective": self.spec["objective"],
                "previous": previous, "feedback": feedback}

    def _execute(self, job, step, steps):
        payload = self._payload(job, step, steps)
        client = self.clients[step["worker"]]
        self.store.update_step(job["job_id"], step["step_no"], "sent")
        event("a2a.task_sent", job_id=job["job_id"], step=step["step_no"], worker=step["worker"],
              round=step["round"], task_key=step["task_key"])
        try:
            task = client.send(payload, summary=f"{step['worker']}: step {step['step_no']} of {job['job_id']}")
            state = (task.get("status") or {}).get("state")
            deadline = time.time() + self.timeout
            while state not in a2a.TERMINAL:
                if time.time() > deadline:
                    raise a2a.A2AUnavailable("timed out waiting for the task")
                time.sleep(1.0)
                task = client.get_task(task["id"])
                state = (task.get("status") or {}).get("state")
        except (a2a.A2AUnavailable, a2a.A2AError) as exc:
            self.store.update_step(job["job_id"], step["step_no"], "interrupted", error=str(exc)[:500])
            self.store.set_job(job["job_id"], "paused", error=f"{step['worker']}: {exc}")
            event("job.paused", job_id=job["job_id"], step=step["step_no"], worker=step["worker"], error=str(exc)[:300])
            raise JobPaused(f"step {step['step_no']} ({step['worker']}) could not finish: {exc}. "
                            f"Fix the cause (python fleet.py status), then: python fleet.py resume {job['job_id']}")
        if state != a2a.COMPLETED:
            err = a2a.status_text(task) or state
            self.store.update_step(job["job_id"], step["step_no"], "failed", error=err[:1000],
                                   a2a_task_id=task.get("id"))
            self.store.set_job(job["job_id"], "paused", error=f"{step['worker']}: {err[:300]}")
            event("job.paused", job_id=job["job_id"], step=step["step_no"], worker=step["worker"], error=err[:300])
            raise JobPaused(f"step {step['step_no']} ({step['worker']}) failed: {err[:300]}. "
                            f"Fix the cause, then: python fleet.py resume {job['job_id']}")
        out = a2a.result_of(task)
        self.store.update_step(job["job_id"], step["step_no"], "completed", output=out, a2a_task_id=task.get("id"))
        event("step.completed", job_id=job["job_id"], step=step["step_no"], worker=step["worker"],
              round=step["round"], verdict=(out or {}).get("verdict") if isinstance(out, dict) else None,
              note=a2a.status_text(task))
        if self._exit_after is not None:
            done = sum(1 for s in self.store.steps(job["job_id"]) if s["status"] == "completed")
            marker = config.data_dir() / f"coord-exit-{self._exit_after}.done"
            if done == self._exit_after and not marker.exists():
                marker.write_text("exited once", encoding="utf-8")
                event("test.coordinator_exit", job_id=job["job_id"], after_steps=done)
                os._exit(18)

    def _finish(self, job, steps) -> dict:
        review = self.spec.get("review")
        outputs = [(s["worker"], json.loads(s["output_json"]) if s["output_json"] else None) for s in steps]
        approved, rounds = None, 0
        if review:
            last_review = [o for w, o in outputs if w == review["reviewer"]]
            approved = bool(last_review) and _verdict(last_review[-1]) == "approve"
            rounds = sum(1 for w, _ in outputs if w == review["reviser"]) - 1
        answer_from = [w for w in self.spec["pipeline"] if not (review and w == review["reviewer"])]
        final_worker = answer_from[-1] if answer_from else outputs[-1][0]
        answer = next((output_text(o) for w, o in reversed(outputs) if w == final_worker), "")
        final = {"answer": answer, "answered_by": final_worker, "approved": approved,
                 "revision_rounds": max(rounds, 0), "steps": len(steps)}
        if any(w["tools"] for w in self.spec["workers"]) and any(s.get("fake") for s in self.spec["mcp_servers"]):
            final["note"] = ("Tool results came from the built-in demo world (sample data, not real sources). "
                             "Facts in this answer are not verified; add real MCP servers in fleet.json for real data.")
        self.store.set_job(job["job_id"], "completed", final=final)
        report = write_report(self.spec, self.store.job(job["job_id"]), self.store.steps(job["job_id"]))
        event("job.completed", job_id=job["job_id"], steps=len(steps), approved=approved, report=str(report))
        return self.store.job(job["job_id"])


def write_report(spec, job, steps):
    final = json.loads(job["final_json"]) if job.get("final_json") else {}
    lines = [f"# {spec['name']}: {job['job_id']}", "", f"**Input:** {job['input']}", "",
             f"**Status:** {job['status']}" + (f" - review: {'approved' if final.get('approved') else 'not approved'} "
                                                f"after {final.get('revision_rounds', 0)} revision round(s)"
                                                if final.get("approved") is not None else ""), "",
             "## Answer", "", (f"> **Note:** {final['note']}\n" if final.get("note") else ""),
             final.get("answer", ""), "", "## Steps", "",
             "| # | Agent | Round | Status | Result |", "|---|---|---|---|---|"]
    for s in steps:
        out = json.loads(s["output_json"]) if s["output_json"] else None
        summary = output_text(out).replace("\n", " ").replace("|", "/")[:100]
        if isinstance(out, dict) and out.get("verdict"):
            summary = f"verdict: {out['verdict']} - {str(out.get('feedback', ''))[:80]}"
        lines.append(f"| {s['step_no']} | {s['worker']} | {s['round']} | {s['status']} | {summary} |")
    path = config.data_dir() / "jobs" / f"{job['job_id']}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path
