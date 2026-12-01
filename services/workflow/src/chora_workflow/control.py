"""Operator-invoked LangGraph controls for a Chora research workflow."""

import argparse
import json
import sys
from functools import partial
from typing import Literal, TypedDict
from uuid import UUID

import httpx
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, ConfigDict, Field

from .protocol import digest


def checked_id(value: str, prefix: str = "") -> str:
    if not value.startswith(prefix) or str(UUID(value[len(prefix) :])) != value[len(prefix) :]:
        raise ValueError("invalid Chora identifier")
    return value


class View(BaseModel):
    model_config = ConfigDict(strict=True)


class Workflow(View):
    id: str
    taskId: str
    projectId: str
    status: str
    stopRequested: bool
    runId: str | None = None


class Attempt(View):
    id: str
    sequence: int
    state: str


class Task(View):
    id: str


class Run(View):
    id: str
    task: Task
    version: int
    status: str
    attemptDetail: Attempt | None = None

    def confirms_coding_idle(self) -> bool:
        if self.attemptDetail is None:
            return self.status == "cancelled"  # Chora can cancel an unstarted Run.
        return self.status in {
            "awaiting_review",
            "revision_required",
            "accepted",
            "completed",
            "cancelled",
        } and self.attemptDetail.state in {"output_submitted", "failed", "interrupted", "cancelled"}


class Observed(View):
    workflow: Workflow
    run: Run | None = None


class Retry(View):
    attempt: str
    version: int = Field(gt=0)
    instructions: str = Field(min_length=1, max_length=4000)


class Result(TypedDict, total=False):
    snapshot: Observed | None
    delivery: Literal["not_sent", "acknowledged", "refused", "unknown"]
    successor: str | None
    outcome: str
    error: str | None


def control_graph(client: httpx.Client, task: str, workflow: str, action: str, retry: Retry | None):
    """One command per invocation. Chora owns the persisted state across invocations."""
    checked_id(task, "task_")
    checked_id(workflow)
    if action not in {"inspect", "cancel", "retry"} or (action == "retry") != (retry is not None):
        raise ValueError("invalid workflow control")
    if retry:
        checked_id(retry.attempt, "attempt_")
        if not retry.instructions.strip():
            raise ValueError("retry instructions are required")

    def read(state: Result, *, before_command: bool):
        try:
            response = client.get(f"/api/tasks/{task}/workflow")
            response.raise_for_status()
            item = Workflow.model_validate(response.json()["workflow"])
            if item.id != workflow or item.taskId != task:
                raise ValueError("workflow binding changed")
            checked_id(item.projectId, "project_")
            run = None
            # The workflow Stop remains available even if rendering its Run fails.
            need_run = not (before_command and action == "cancel" and not item.stopRequested)
            if item.runId and need_run:
                checked_id(item.runId, "run_")
                response = client.get(f"/api/runs/{item.runId}")
                response.raise_for_status()
                run = Run.model_validate(response.json())
                if run.id != item.runId or run.task.id != task:
                    raise ValueError("run binding changed")
                if run.attemptDetail:
                    checked_id(run.attemptDetail.id, "attempt_")
            return {"snapshot": Observed(workflow=item, run=run)}
        except (httpx.HTTPError, KeyError, ValueError, TypeError):
            return {
                "snapshot": None,
                "error": "could not verify the current Chora state",
            }

    def route(state: Result):
        snapshot = state["snapshot"]
        if not snapshot or action == "inspect":
            return "result"
        if action == "cancel":
            return "result" if snapshot.workflow.stopRequested else "cancel"
        return "retry"

    def post(path, payload, key, predecessor: Run | None = None):
        try:
            response = client.post(path, json=payload, headers={"Idempotency-Key": key})
        except httpx.RequestError:
            return {
                "delivery": "unknown",
                "error": "Chora command response unavailable",
            }
        if response.is_success:
            if predecessor:
                try:
                    run = Run.model_validate(response.json())
                    successor = run.attemptDetail
                    if (
                        run.id != predecessor.id
                        or run.task.id != task
                        or not successor
                        or run.version <= predecessor.version
                        or successor.sequence != predecessor.attemptDetail.sequence + 1
                        or successor.id == predecessor.attemptDetail.id
                    ):
                        raise ValueError("unexpected successor")
                    return {
                        "delivery": "acknowledged",
                        "successor": checked_id(successor.id, "attempt_"),
                    }
                except (TypeError, ValueError):
                    return {
                        "delivery": "unknown",
                        "error": "Chora successor receipt unavailable",
                    }
            return {"delivery": "acknowledged"}
        # A server error can occur after the transaction or process launch.
        return {
            "delivery": "refused" if 400 <= response.status_code < 500 else "unknown",
            "error": f"Chora returned HTTP {response.status_code}",
        }

    def cancel(state: Result):
        item = state["snapshot"].workflow
        # The workflow endpoint closes research admission and delegates the bound
        # Run to Chora's cancellation service, including its supervisor cleanup.
        path = f"/api/projects/{item.projectId}/workflows/{workflow}/stop"
        return post(path, {}, f"{workflow}:stop")

    def retry_run(state: Result):
        snapshot = state["snapshot"]
        run = snapshot.run
        if (
            snapshot.workflow.stopRequested
            or run is None
            or run.status != "revision_required"
            or run.attemptDetail is None
            or run.attemptDetail.id != retry.attempt
            or run.version != retry.version
        ):
            return {
                "delivery": "not_sent",
                "error": "current Run and Attempt do not match a pending revision",
            }
        payload = {"expectedVersion": retry.version, "instructions": retry.instructions}
        key = digest([workflow, run.id, retry.attempt, "retry", payload])
        return post(f"/api/runs/{run.id}/retry", payload, key, run)

    def result(state: Result):
        snapshot = state.get("snapshot")
        if not snapshot:
            return {"outcome": "unresolved"}
        if action == "inspect":
            return {"outcome": "observed"}
        if action == "cancel" and snapshot.workflow.stopRequested:
            if snapshot.workflow.status == "stopping":
                return {"outcome": "stopping"}
            if snapshot.workflow.status == "stopped":
                run = snapshot.run
                if run and not run.confirms_coding_idle():
                    return {"outcome": "unresolved"}
                return {"outcome": "stopped"}
            return {"outcome": "unresolved"}
        if state.get("error"):
            return {"outcome": "unresolved" if state["delivery"] == "unknown" else "refused"}
        run = snapshot.run
        if (
            action == "retry"
            and not snapshot.workflow.stopRequested
            and run
            and run.attemptDetail
            and run.attemptDetail.id == state.get("successor")
            and (
                run.status == "running"
                and run.attemptDetail.state == "running"
                or run.attemptDetail.state == "output_submitted"
            )
        ):
            # The successor can finish between the acknowledgement and the GET.
            return {"outcome": "retried"}
        return {"outcome": "unresolved"}

    graph = StateGraph(Result)
    graph.add_node("read_chora", partial(read, before_command=True))
    graph.add_node("cancel", cancel)
    graph.add_node("retry", retry_run)
    graph.add_node("read_result", partial(read, before_command=False))
    graph.add_node("result", result)
    graph.add_edge(START, "read_chora")
    graph.add_conditional_edges("read_chora", route, ["result", "cancel", "retry"])
    graph.add_edge("cancel", "read_result")
    graph.add_edge("retry", "read_result")
    graph.add_edge("read_result", "result")
    graph.add_edge("result", END)
    return graph.compile()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", required=True, type=int, help="Local Chora HTTP port")
    parser.add_argument("--task", required=True)
    parser.add_argument("--workflow", required=True)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("inspect")
    actions.add_parser("cancel")
    retry_parser = actions.add_parser("retry")
    retry_parser.add_argument("--attempt", required=True)
    retry_parser.add_argument("--version", required=True, type=int)
    retry_parser.add_argument("--instructions", required=True)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("invalid Chora port")
    try:
        retry = (
            Retry(
                attempt=args.attempt,
                version=args.version,
                instructions=args.instructions,
            )
            if args.action == "retry"
            else None
        )
        with httpx.Client(
            base_url=f"http://127.0.0.1:{args.port}",
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(150, connect=5),
        ) as client:
            graph = control_graph(client, args.task, args.workflow, args.action, retry)
            result = graph.invoke({"delivery": "not_sent"})
    except ValueError as exc:
        parser.error(str(exc))
    snapshot = result["snapshot"]
    print(json.dumps({**result, "snapshot": snapshot.model_dump() if snapshot else None}))
    return 0 if result["outcome"] in {"observed", "stopped", "retried"} else 1


if __name__ == "__main__":
    sys.exit(main())
