package employeechat

// Orchestrator lifecycle gates (services/employees/orchestrator.py).
//
// This file deliberately ports ONLY the pre-checks that run BEFORE the
// repository calls owned by internal/employeelogic:
//   - continue_run's SERVICE_CLOSED / CONTINUE_TIMEOUT_REQUIRED /
//     CONTINUE_PROCESS_GONE gates, then employeelogic.ContinueDecision;
//   - recover's SERVICE_ACTIVE gate, then employeelogic's own
//     CanMarkInterrupted-driven recovery loop.
// The repository decisions themselves (continue budget remainder, root reopen,
// restart-reminder selection/order via employeelogic.RestartReminders) are NOT
// repeated here.
//
// Not ported (effectful): asyncio task bookkeeping, the `_tasks` dict, the
// _closed/_closing flags' actual mutation, aclose's cancellation and the
// repository.recover() call.

// ContinueProcessGoneMessage is orchestrator.continue_run's
// CONTINUE_PROCESS_GONE text (the in-memory flow of the previous boot is gone;
// a restart never resumes).
const ContinueProcessGoneMessage = "要接着做的那件活的过程已经不在了（重启过或太早被淘汰），这件没做；要做就重新派一件。"

// ContinueTimeoutRequiredMessage is CONTINUE_TIMEOUT_REQUIRED (spec §5.4 B7).
const ContinueTimeoutRequiredMessage = "Error: continue 要写 timeout_seconds（正整数秒）：从现在起再给多久；时限没有变。"

// ServiceClosedMessage is orchestrator.continue_run's SERVICE_CLOSED text
// (start() uses the English "orchestrator is closed" for its own gate).
const ServiceClosedMessage = "子智能体管理器已停止"

// ContinueGate mirrors orchestrator.continue_run's ordered pre-checks:
//  1. the manager is closed/closing → SERVICE_CLOSED;
//  2. normalize_timeout(timeout_seconds) <= 0 → CONTINUE_TIMEOUT_REQUIRED;
//  3. the run was never executed in THIS boot → CONTINUE_PROCESS_GONE.
//
// It returns the normalised timeout to hand to employeelogic.ContinueDecision.
func ContinueGate(closed, closing bool, written any, executedThisBoot bool) (int, error) {
	if closed || closing {
		return 0, newError("SERVICE_CLOSED", ServiceClosedMessage)
	}
	seconds := NormalizeTimeout(written)
	if seconds <= 0 {
		return 0, newError("CONTINUE_TIMEOUT_REQUIRED", ContinueTimeoutRequiredMessage)
	}
	if !executedThisBoot {
		return 0, newError("CONTINUE_PROCESS_GONE", ContinueProcessGoneMessage)
	}
	return seconds, nil
}

// RecoverGate mirrors orchestrator.recover's guard: recovery is refused while
// any owned task is still running (stop owned tasks before recovery).
func RecoverGate(ownedTasksRunning int) error {
	if ownedTasksRunning > 0 {
		return newError("SERVICE_ACTIVE", "stop owned tasks before recovery")
	}
	return nil
}
