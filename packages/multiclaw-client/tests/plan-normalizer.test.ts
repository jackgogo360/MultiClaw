import { describe, expect, it } from "vitest";
import { normalizePlanView, normalizeStepStatus, readPlanReference } from "../src/plan-normalizer";

const ref = {
  schema_version: 1,
  tenant_id: "t",
  workspace_id: "w",
  session_id: "s",
  run_id: "r",
  plan_id: "p",
  plan_version: 1,
  aggregate_version: 2,
};

describe("normalizeStepStatus", () => {
  it("maps legacy and unknown values to pending", () => {
    expect(normalizeStepStatus("not_started")).toBe("pending");
    expect(normalizeStepStatus("bogus")).toBe("pending");
    expect(normalizeStepStatus("running")).toBe("running");
    expect(normalizeStepStatus(undefined)).toBe("pending");
  });
});

describe("readPlanReference", () => {
  it("accepts a complete reference and rejects malformed ones", () => {
    expect(readPlanReference(ref)).toEqual(ref);
    expect(readPlanReference({ ...ref, schema_version: 2 })).toBeNull();
    expect(readPlanReference({ ...ref, plan_id: "" })).toBeNull();
    expect(readPlanReference({ ...ref, plan_version: 0 })).toBeNull();
    expect(readPlanReference({ ...ref, run_id: null })).toBeNull();
    expect(readPlanReference(null)).toBeNull();
  });
});

describe("normalizePlanView", () => {
  it("resolves dependencies to logical keys and merges latest attempts and run state", () => {
    const plan = normalizePlanView({
      plan_id: "p",
      session_id: "s",
      runs: [{ run_id: "run-1", status: "completed", final_summary_available: false }],
      latest_attempts: [{ plan_version: 1, step_id: "b", status: "succeeded", attempt: 2, result_summary: "ok" }],
      versions: [
        {
          plan_version: 1,
          steps: [
            { step_id: "a", logical_step_key: "first", ordinal: 1, title: "A" },
            { step_id: "b", logical_step_key: "second", ordinal: 2, title: "B", dependency_ids: ["a"] },
          ],
        },
      ],
    });
    const [a, b] = plan.versions[0].steps;
    expect(a.status).toBe("pending");
    expect(b.depends_on).toEqual(["first"]);
    expect(b.status).toBe("succeeded");
    expect(b.attempt).toBe(2);
    expect(b.result_summary).toBe("ok");
    expect(plan.active_run_id).toBe("run-1");
    expect(plan.run_status).toBe("completed");
    expect(plan.summary_retry_available).toBe(true);
  });

  it("tolerates empty input", () => {
    const plan = normalizePlanView(undefined);
    expect(plan.status).toBe("awaiting_approval");
    expect(plan.versions).toEqual([]);
  });
});
