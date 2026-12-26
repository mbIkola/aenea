import { invoke } from "@tauri-apps/api/core";

export type CaseStatus = "new" | "reviewed" | "not_suitable";
export type OperatorStatus = Exclude<CaseStatus, "new">;

export interface CasePreview {
  id: string;
  group: string;
  status: CaseStatus;
  priority: "high" | "ordinary";
  text: string;
  sent_at: string;
  decision: { summary: string; reason: string } | null;
}

export interface CaseCard extends CasePreview {
  messages: { id: string; sender: string | null; text: string; sent_at: string }[];
}

export interface Queue {
  demo: boolean;
  cases: CasePreview[];
}

type Request =
  | { op: "list_cases" }
  | { op: "get_case"; case_id: string }
  | { op: "set_status"; case_id: string; status: OperatorStatus };

export class QueueError extends Error {}

async function request<T>(request: Request): Promise<T> {
  const response = await invoke<{ ok: true; data: T } | { ok: false; error: string }>(
    "queue_request", { request },
  );
  if (!response.ok) throw new QueueError(response.error);
  return response.data;
}

export const listCases = () => request<Queue>({ op: "list_cases" });
export const getCase = (id: string) => request<CaseCard>({ op: "get_case", case_id: id });
export const setStatus = (id: string, status: OperatorStatus) =>
  request<null>({ op: "set_status", case_id: id, status });
export const runtimeRunning = () => invoke<boolean>("runtime_running");
