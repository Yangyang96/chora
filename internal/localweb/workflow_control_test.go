package localweb

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"testing"
	"time"

	"github.com/Yangyang96/chora/internal/domain"
	"github.com/Yangyang96/chora/internal/store"
)

func TestWorkflowLangGraphControlJourney(t *testing.T) {
	python, dsn := os.Getenv("CHOR50_TEST_PYTHON"), os.Getenv("CHOR50_TEST_DSN")
	if python == "" || dsn == "" {
		t.Skip("requires the workflow Python package and disposable PostgreSQL")
	}
	s, runtime, task, _ := workflowFixture(t)
	script, err := filepath.Abs("../../services/workflow/tests/product_worker.py")
	if err != nil {
		t.Fatal(err)
	}
	s.workflowBridge = postgresResearchBridge{python, script, dsn}
	w, run := rejectedWorkflowRun(t, s, runtime, task)
	server := httptest.NewServer(s.Handler())
	defer server.Close()
	address, err := url.Parse(server.URL)
	if err != nil {
		t.Fatal(err)
	}
	type observation struct {
		Outcome  string
		Delivery string
		Snapshot struct {
			Workflow struct {
				Status        string
				StopRequested bool
			}
			Run struct {
				ID            string
				Status        domain.RunState
				Version       uint64
				AttemptDetail struct {
					ID       string
					State    domain.AttemptState
					Sequence int
				}
			}
		}
	}
	control := func(wantExit int, args ...string) observation {
		t.Helper()
		fixed := []string{"-m", "chora_workflow.control", "--port", address.Port(), "--task", task.ID, "--workflow", w.ID}
		output, err := exec.CommandContext(t.Context(), python, append(fixed, args...)...).CombinedOutput()
		var exitErr *exec.ExitError
		if wantExit == 0 && err != nil || wantExit != 0 && (!errors.As(err, &exitErr) || exitErr.ExitCode() != wantExit) {
			t.Fatalf("control %s: %v, %s", args[0], err, output)
		}
		var result observation
		if err := json.Unmarshal(output, &result); err != nil {
			t.Fatalf("control receipt: %v: %s", err, output)
		}
		return result
	}
	before := control(0, "inspect")
	first := before.Snapshot.Run.AttemptDetail.ID
	if before.Outcome != "observed" || first == "" || before.Snapshot.Run.ID != run.ID().String() || before.Snapshot.Run.Version != run.Version() {
		t.Fatalf("initial Run %+v", before)
	}
	retry := []string{"retry", "--attempt", first, "--version", strconv.FormatUint(run.Version(), 10), "--instructions", "Add the reviewed explanation."}
	after := control(0, retry...)
	current := after.Snapshot.Run
	if after.Outcome != "retried" || after.Delivery != "acknowledged" || current.ID != run.ID().String() || current.Status != domain.RunStateRunning || current.AttemptDetail.ID == first || current.AttemptDetail.Sequence != 2 || current.AttemptDetail.State != domain.AttemptStateRunning {
		t.Fatalf("successor %+v", after)
	}
	if stale := control(1, retry...); stale.Outcome != "refused" || stale.Delivery != "not_sent" {
		t.Fatalf("predecessor replay %+v", stale)
	}
	cancelled := control(0, "cancel")
	child := cancelled.Snapshot.Run
	if cancelled.Outcome != "stopped" || !cancelled.Snapshot.Workflow.StopRequested || cancelled.Snapshot.Workflow.Status != "stopped" || child.ID != current.ID || child.Status != domain.RunStateCancelled || child.AttemptDetail.ID != current.AttemptDetail.ID || child.AttemptDetail.State != domain.AttemptStateCancelled {
		t.Fatalf("cancel %+v", cancelled)
	}
	if again := control(0, "cancel"); again.Outcome != "stopped" || again.Delivery != "not_sent" {
		t.Fatalf("stop replay %+v", again)
	}
	if starts, _ := runtime.snapshot(); starts != 2 {
		t.Fatalf("expected original and successor only; got %d starts", starts)
	}
}

func TestWorkflowStopRequiresFinalizedRuntimeAndStaysConfirmed(t *testing.T) {
	s, runtime, task, _ := workflowFixture(t)
	w, run := rejectedWorkflowRun(t, s, runtime, task)
	ctx := context.Background()
	attempt, err := s.store.Reader().GetCurrentAttempt(ctx, run.ID())
	if err != nil {
		t.Fatal(err)
	}
	session, err := s.store.Reader().GetRuntimeSessionForAttempt(ctx, attempt.ID())
	if err != nil || session.FinalizedAt.IsZero() {
		t.Fatalf("fixture cleanup: %+v %v", session, err)
	}
	finalized := session.FinalizedAt
	session.FinalizedAt = time.Time{}
	save := func() {
		t.Helper()
		version := session.Version
		session.Version++
		if err := s.store.WithinWriteTx(ctx, func(tx store.WriteTx) error {
			return tx.SaveRuntimeSessionCAS(ctx, version, session)
		}); err != nil {
			t.Fatal(err)
		}
	}
	save()
	stop := func(key string) domain.WorkflowExecution {
		t.Helper()
		var result domain.WorkflowExecution
		requestJSONWithHeaders(t, s.Handler(), http.MethodPost, workflowPath(w, "stop"), map[string]any{}, map[string]string{"Idempotency-Key": key}, 200, &result)
		return result
	}
	if got := stop("unconfirmed"); got.Status != "unresolved" || !got.StopRequested {
		t.Fatalf("missing cleanup became terminal: %+v", got)
	}
	session.FinalizedAt = finalized
	save()
	if got := stop("confirm"); got.Status != "stopped" {
		t.Fatalf("restored cleanup: %+v", got)
	}
	if err := s.service.MarkWorkflow(ctx, w.ID, "unresolved", "late delivery"); err != nil {
		t.Fatal(err)
	}
	s.workflowBridge = nil
	if got := stop("replayed"); got.Status != "stopped" {
		t.Fatalf("late delivery or replay reopened stop: %+v", got)
	}
}
