"""Faults at the Chora HTTP boundary; no model or runtime is launched."""

import json
from uuid import uuid4

import httpx
import pytest

from chora_workflow.control import Retry, control_graph


TASK, PROJECT, RUN, ATTEMPT = [
    f"{kind}_{uuid4()}" for kind in ("task", "project", "run", "attempt")
]
WORKFLOW = str(uuid4())


class Chora:
    def __init__(self):
        self.workflow = {
            "id": WORKFLOW,
            "taskId": TASK,
            "projectId": PROJECT,
            "status": "coding",
            "stopRequested": False,
            "runId": RUN,
        }
        self.run = {
            "id": RUN,
            "task": {"id": TASK},
            "status": "running",
            "version": 7,
            "attemptDetail": {"id": ATTEMPT, "sequence": 1, "state": "running"},
        }
        self.posts = []
        self.stop_status = "stopped"
        self.drop_reply = False
        self.lose_readback = False
        self.run_view_down = False
        self.successor_started = True

    def handle(self, request):
        path = request.url.path
        if request.method == "GET":
            if self.posts and self.lose_readback:
                raise httpx.ReadError("readback unavailable")
            if path == f"/api/tasks/{TASK}/workflow":
                return httpx.Response(200, json={"workflow": self.workflow})
            assert path == f"/api/runs/{RUN}"
            if self.run_view_down:
                return httpx.Response(503)
            return httpx.Response(200, json=self.run)
        assert request.method == "POST"
        self.posts.append((path, json.loads(request.content), request.headers["Idempotency-Key"]))
        if path == f"/api/projects/{PROJECT}/workflows/{WORKFLOW}/stop":
            self.workflow.update(stopRequested=True, status=self.stop_status)
            if self.stop_status == "stopped":
                self.run.update(status="cancelled")
                self.run["attemptDetail"]["state"] = "cancelled"
        else:
            assert path == f"/api/runs/{RUN}/retry"
            self.run.update(
                status="running" if self.successor_started else "ready",
                version=9,
                attemptDetail={
                    "id": f"attempt_{uuid4()}",
                    "sequence": 2,
                    "state": "running" if self.successor_started else "created",
                },
            )
        if self.drop_reply:
            raise httpx.ReadError("response lost after commit")
        return httpx.Response(200, json=self.run if path.endswith("/retry") else self.workflow)

    def invoke(self, action):
        retry = (
            Retry(attempt=ATTEMPT, version=7, instructions="Apply the reviewed change.")
            if action == "retry"
            else None
        )
        with httpx.Client(
            base_url="http://127.0.0.1", transport=httpx.MockTransport(self.handle)
        ) as client:
            return control_graph(client, TASK, WORKFLOW, action, retry).invoke(
                {"delivery": "not_sent"}
            )


@pytest.mark.parametrize("status", ["stopping", "unresolved", "stopped"])
def test_cancel_reports_chora_state_after_response_loss(status):
    api = Chora()
    api.stop_status, api.drop_reply = status, True
    result = api.invoke("cancel")
    assert result["outcome"] == status and result["delivery"] == "unknown"
    assert result["snapshot"].workflow.stopRequested
    assert api.invoke("cancel")["outcome"] == status
    assert len(api.posts) == 1


def test_missing_readback_cannot_confirm_stop_from_post():
    api = Chora()
    api.lose_readback = True
    result = api.invoke("cancel")
    assert result["delivery"] == "acknowledged"
    assert result["outcome"] == "unresolved" and result["snapshot"] is None


def test_unavailable_run_view_does_not_prevent_chora_from_stopping_its_run():
    api = Chora()
    api.run_view_down = True
    assert api.invoke("cancel")["outcome"] == "unresolved"
    assert api.run["status"] == "cancelled" and len(api.posts) == 1
    api.run_view_down = False
    assert api.invoke("cancel")["outcome"] == "stopped"
    assert len(api.posts) == 1


@pytest.mark.parametrize(
    "run_state,attempt_state,expected",
    [
        ("running", "running", "unresolved"),
        ("ready", "created", "unresolved"),
        ("awaiting_verification", "output_submitted", "unresolved"),
        ("cancelled", "starting", "unresolved"),
        ("cancelled", "unknown", "unresolved"),
        ("awaiting_review", "output_submitted", "stopped"),
        ("cancelled", None, "stopped"),
    ],
)
def test_stop_compares_workflow_with_the_bound_run(run_state, attempt_state, expected):
    api = Chora()
    api.workflow.update(stopRequested=True, status="stopped")
    api.run["status"] = run_state
    if attempt_state is None:
        api.run["attemptDetail"] = None
    else:
        api.run["attemptDetail"]["state"] = attempt_state
    assert api.invoke("cancel")["outcome"] == expected
    assert not api.posts


@pytest.mark.parametrize("lost", [False, True])
def test_retry_is_bound_to_predecessor_and_version(lost):
    api = Chora()
    api.run.update(status="revision_required")
    api.drop_reply = lost
    result = api.invoke("retry")
    assert result["outcome"] == ("unresolved" if lost else "retried")
    assert result["snapshot"].run.id == RUN
    assert result["snapshot"].run.attemptDetail.id != ATTEMPT
    assert api.invoke("retry")["outcome"] == "refused"
    assert api.invoke("inspect")["snapshot"].run.attemptDetail.sequence == 2
    assert len(api.posts) == 1
    path, body, key = api.posts[0]
    assert path == f"/api/runs/{RUN}/retry" and key
    assert body == {"expectedVersion": 7, "instructions": "Apply the reviewed change."}


def test_prepared_successor_does_not_confirm_a_started_retry():
    api = Chora()
    api.run.update(status="revision_required")
    api.successor_started = False
    result = api.invoke("retry")
    assert result["outcome"] == "unresolved" and result["delivery"] == "acknowledged"
    assert result["snapshot"].run.attemptDetail.state == "created"


def test_stop_overtakes_retry_before_readback(monkeypatch):
    api = Chora()
    api.run.update(status="revision_required")
    handle = api.handle

    def stopping(request):
        response = handle(request)
        if request.method == "POST":
            api.workflow.update(stopRequested=True, status="stopping")
        return response

    monkeypatch.setattr(api, "handle", stopping)
    result = api.invoke("retry")
    assert result["outcome"] == "unresolved" and result["delivery"] == "acknowledged"
    assert result["snapshot"].workflow.stopRequested


@pytest.mark.parametrize("change", ["task", "workflow", "run", "attempt", "version", "stopped"])
def test_changed_identity_or_authority_cannot_dispatch(change):
    api = Chora()
    api.run.update(status="revision_required")
    if change == "task":
        api.run["task"]["id"] = f"task_{uuid4()}"
    elif change == "workflow":
        api.workflow["id"] = str(uuid4())
    elif change == "run":
        api.run["id"] = f"run_{uuid4()}"
    elif change == "attempt":
        api.run["attemptDetail"]["id"] = f"attempt_{uuid4()}"
    elif change == "version":
        api.run["version"] += 1
    else:
        api.workflow.update(stopRequested=True)
    assert api.invoke("retry")["outcome"] in {"unresolved", "refused"}
    assert not api.posts
