import argparse
import json
import shutil
import subprocess
import sys
import time

from pathlib import Path
from typing import Dict, List, Mapping, Optional, Tuple


ROOT = Path(__file__).resolve().parent
ASSIGNMENT_ROOT = ROOT / "Assignment2_COMP_580-main"
SPARTACUS_ROOT = ROOT / "Spartacus-main"

sys.path.insert(0, str(SPARTACUS_ROOT))

from spartacus import config, context, provider, security  # noqa: E402
from spartacus.harness import Harness  # noqa: E402

from content import ContentDecision, ContentReuse  # noqa: E402
from policy import ReuseDecision, TaskReusePolicy, create_policy  # noqa: E402


MODEL = "gemini-3.5-flash-lite"
CONFIGURATIONS = ("baseline", "task", "content", "combined")
DATASETS = ("tickets", "bugs", "docs", "citations", "hosts", "configs", "threads", "logs")
PROMPT = (
    "Complete the task in task.json by following INSTRUCTIONS.md. Use only files in this "
    "working directory, do not access hidden evaluation data, and write the required JSON "
    "result to answer.json. Do not modify task.json, history.jsonl, INSTRUCTIONS.md, or any "
    "reference files. Only answer.json should be written."
)


class AgentMetrics:
    def __init__(self) -> None:
        self.tool_calls = 0
        self.model_requests = 0
        self.input_tokens = 0
        self.output_tokens = 0

    def record_reply(self, reply: Mapping[str, object]) -> None:
        self.model_requests += 1
        usage = reply.get("usage")
        if isinstance(usage, Mapping):
            self.input_tokens += int(usage.get("input", 0))
            self.output_tokens += int(usage.get("output", 0))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run Assignment 2 MinHash experiments.")
    parser.add_argument("--dataset", required=True, choices=DATASETS)
    parser.add_argument("--configuration", required=True, choices=CONFIGURATIONS)
    parser.add_argument("--limit", type=int, default=None, help="Maximum number of incoming tasks")
    parser.add_argument("--task-id", help="Run one incoming task id instead of the full dataset")
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--max-turns", type=int, default=40)
    parser.add_argument("--task-thresh", type=float, default=0.85)
    parser.add_argument("--content-thresh", type=float, default=0.75)
    parser.add_argument("--results-dir", type=Path, default=ROOT / "results")
    return parser


def load_json(path: Path) -> Dict[str, object]:
    with path.open(encoding="utf-8") as f:
        value = json.load(f)
    if not isinstance(value, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return value


def select_tasks(incoming_dir: Path, task_id: Optional[str], limit: Optional[int]) -> List[Path]:
    if limit is not None and limit < 0:
        raise ValueError("--limit cannot be negative")

    if task_id:
        path = incoming_dir / f"{task_id}.json"
        if not path.is_file():
            raise FileNotFoundError(f"Incoming task not found: {path}")
        tasks = [path]
    else:
        tasks = sorted(incoming_dir.glob("*.json"))

    return tasks if limit is None else tasks[:limit]


def build_policy(dataset: str, env_dir: Path, configuration: str, thresh: float) -> Tuple[Optional[TaskReusePolicy], float]:
    if configuration not in ("task", "combined"):
        return None, 0.0

    started = time.perf_counter()
    policy = create_policy(dataset, env_dir / "history.jsonl", thresh=thresh)
    return policy, time.perf_counter() - started


def complete(model: str, system: str, messages: List[Dict[str, object]], tools: Optional[List[Dict[str, object]]], metrics: AgentMetrics) -> Dict[str, object]:
    reply = provider.complete(model, system, messages, tools)
    metrics.record_reply(reply)
    return reply


def execute_tool(call: Mapping[str, object], agent: Harness) -> str:
    reason = agent.policy.check(call)
    if reason:
        return f"BLOCKED: {reason}"

    name = call.get("name")
    tool = agent.tools.get(name)
    if tool is None:
        return f"ERROR: unknown tool {name}"

    args = call.get("args")
    if not isinstance(args, Mapping):
        return "ERROR: tool arguments must be an object"

    try:
        return str(tool.run(**dict(args)))
    except Exception as e:
        return f"ERROR: {type(e).__name__}: {e}"


def tool_source_id(call: Mapping[str, object], tool_num: int) -> str:
    args = call.get("args")
    if isinstance(args, Mapping):
        path = args.get("path")
        if isinstance(path, str) and path.strip():
            return path
        command = args.get("command")
        if isinstance(command, str) and command.strip():
            return f"bash call {tool_num}"
    return f"{call.get('name', 'tool')} call {tool_num}"


def answer_ready(answer_path: Path) -> bool:
    if not answer_path.is_file():
        return False
    try:
        return isinstance(load_json(answer_path), dict)
    except (OSError, ValueError, json.JSONDecodeError):
        return False


def run_agent(env_dir: Path, model: str, max_turns: int, content_reuse: Optional[ContentReuse]) -> AgentMetrics:
    metrics = AgentMetrics()
    agent = Harness(
        workdir=str(env_dir),
        model=model,
        policy=security.Policy("yolo"),
        persist=False,
        max_turns=max_turns,
        enable_subagents=False,
    )
    messages: List[Dict[str, object]] = [{"role": "user", "text": PROMPT}]
    tool_specs = [tool.spec for tool in agent.tools.values()]

    for _ in range(max_turns):
        messages[:] = context.compact(model, messages, agent.budget_tokens)
        reply = complete(model, agent.system, messages, tool_specs, metrics)
        tool_calls = reply.get("tool_calls")
        if not isinstance(tool_calls, list):
            raise ValueError("Model reply tool_calls must be a list")

        messages.append({
            "role": "assistant",
            "text": str(reply.get("text") or ""),
            "tool_calls": tool_calls,
        })

        if not tool_calls:
            answer_path = env_dir / "answer.json"
            if answer_ready(answer_path):
                return metrics
            messages.append({
                "role": "user",
                "text": "answer.json is missing or invalid. Continue the task and use write_file to create a valid answer.json before finishing.",
            })
            continue

        for call in tool_calls:
            if not isinstance(call, Mapping):
                raise ValueError("Tool call must be an object")

            metrics.tool_calls += 1
            result = execute_tool(call, agent)
            if content_reuse is not None:
                decision = content_reuse.process(
                    result,
                    source_id=tool_source_id(call, metrics.tool_calls),
                    tool_name=str(call.get("name") or ""),
                )
                result = decision.text

            messages.append({
                "role": "tool",
                "name": str(call.get("name") or ""),
                "text": result,
            })

    return metrics


def verify_answer(dataset: str, tid: str, answer_path: Path) -> Tuple[bool, str]:
    verify_path = ASSIGNMENT_ROOT / "assignment2" / "datasets" / dataset / "verify.py"
    done = subprocess.run(
        [sys.executable, str(verify_path), "--tid", tid, "--answer", str(answer_path)],
        cwd=ASSIGNMENT_ROOT,
        capture_output=True,
        text=True,
    )
    output = (done.stdout + done.stderr).strip()
    return done.returncode == 0, output


def archive_answer(answer_path: Path, task_results_dir: Path) -> None:
    task_results_dir.mkdir(parents=True, exist_ok=True)
    if answer_path.is_file():
        shutil.copyfile(answer_path, task_results_dir / "answer.json")


def append_metrics(path: Path, row: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(dict(row), sort_keys=True) + "\n")


def append_content_audit(path: Path, tid: str, decision: ContentDecision) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {
        "tid": tid,
        "source_id": decision.source_id,
        "similarity": decision.sim,
        "original_chars": decision.original_chars,
        "output_chars": decision.output_chars,
        "saved_chars": decision.original_chars - decision.output_chars,
        "replacement": decision.text,
    }
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, sort_keys=True) + "\n")


def run_task(dataset: str, configuration: str, task_path: Path, env_dir: Path, policy: Optional[TaskReusePolicy], policy_build_seconds: float, model: str, max_turns: int, content_thresh: float, results_dir: Path) -> Dict[str, object]:
    task = load_json(task_path)
    tid = task.get("tid")
    if not isinstance(tid, str) or not tid.strip():
        raise ValueError(f"Task has no valid tid: {task_path}")

    active_task_path = env_dir / "task.json"
    answer_path = env_dir / "answer.json"
    shutil.copyfile(task_path, active_task_path)
    if answer_path.exists():
        answer_path.unlink()

    task_results_dir = results_dir / configuration / dataset / tid
    task_results_dir.mkdir(parents=True, exist_ok=True)
    audit_path = task_results_dir / "content-audit.jsonl"
    if audit_path.exists():
        audit_path.unlink()

    started = time.perf_counter()
    task_lookup_seconds = 0.0
    decision = ReuseDecision.no_match()
    agent_metrics = AgentMetrics()
    content_reuse = None
    if configuration in ("content", "combined"):
        content_reuse = ContentReuse(
            thresh=content_thresh,
            on_reuse=lambda content_decision: append_content_audit(audit_path, tid, content_decision),
        )
    runner_error = None

    try:
        if policy is not None:
            lookup_started = time.perf_counter()
            decision = policy.find_match(task)
            task_lookup_seconds = time.perf_counter() - lookup_started

        if decision.reused:
            with answer_path.open("w", encoding="utf-8") as f:
                json.dump(decision.ans, f, indent=2, sort_keys=True)
                f.write("\n")
        else:
            agent_metrics = run_agent(env_dir, model, max_turns, content_reuse)
    except Exception as e:
        runner_error = f"{type(e).__name__}: {e}"

    passed, verifier_output = verify_answer(dataset, tid, answer_path)

    if passed and policy is not None and not decision.reused:
        try:
            policy.add_verified(task, load_json(answer_path))
        except Exception as e:
            runner_error = runner_error or f"Verified answer indexing failed: {type(e).__name__}: {e}"

    completion_seconds = time.perf_counter() - started
    content_stats = content_reuse.stats() if content_reuse is not None else None
    content_lookup_seconds = content_stats.lookup_seconds if content_stats else 0.0

    archive_answer(answer_path, task_results_dir)
    with (task_results_dir / "verifier.txt").open("w", encoding="utf-8") as f:
        f.write(verifier_output + ("\n" if verifier_output else ""))

    row = {
        "dataset": dataset,
        "tid": tid,
        "configuration": configuration,
        "model": model,
        "passed": passed,
        "task_reused": decision.reused,
        "reuse_source": decision.source_id,
        "task_similarity": decision.sim,
        "content_reuses": content_stats.reused_outputs if content_stats else 0,
        "content_original_chars": content_stats.original_chars if content_stats else 0,
        "content_output_chars": content_stats.output_chars if content_stats else 0,
        "tool_calls": agent_metrics.tool_calls,
        "model_requests": agent_metrics.model_requests,
        "input_tokens": agent_metrics.input_tokens,
        "output_tokens": agent_metrics.output_tokens,
        "completion_seconds": completion_seconds,
        "policy_build_seconds": policy_build_seconds,
        "task_lookup_seconds": task_lookup_seconds,
        "content_lookup_seconds": content_lookup_seconds,
        "reuse_overhead_seconds": task_lookup_seconds + content_lookup_seconds,
        "runner_error": runner_error,
    }
    append_metrics(results_dir / configuration / dataset / "metrics.jsonl", row)
    return row


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    config.load()

    dataset_dir = ASSIGNMENT_ROOT / "assignment2" / "datasets" / args.dataset
    env_dir = dataset_dir / "env"
    incoming_dir = env_dir / "incoming"
    if not incoming_dir.is_dir():
        raise FileNotFoundError(f"Dataset incoming directory not found: {incoming_dir}")

    tasks = select_tasks(incoming_dir, args.task_id, args.limit)
    policy, policy_build_seconds = build_policy(args.dataset, env_dir, args.configuration, args.task_thresh)
    metrics_path = args.results_dir / args.configuration / args.dataset / "metrics.jsonl"
    if tasks and metrics_path.exists():
        metrics_path.unlink()

    passed = 0
    for task_num, task_path in enumerate(tasks, start=1):
        row = run_task(
            dataset=args.dataset,
            configuration=args.configuration,
            task_path=task_path,
            env_dir=env_dir,
            policy=policy,
            policy_build_seconds=policy_build_seconds,
            model=args.model,
            max_turns=args.max_turns,
            content_thresh=args.content_thresh,
            results_dir=args.results_dir,
        )
        passed += int(row["passed"])
        status = "PASS" if row["passed"] else "FAIL"
        reuse = " task-reused" if row["task_reused"] else ""
        error = f" error={row['runner_error']}" if row["runner_error"] else ""
        print(f"[{task_num}/{len(tasks)}] {row['tid']}: {status}{reuse}{error}")

    print(f"Completed {len(tasks)} tasks: {passed} passed, {len(tasks) - passed} failed")
    print(f"Metrics: {args.results_dir / args.configuration / args.dataset / 'metrics.jsonl'}")
    return 0 if passed == len(tasks) else 1


if __name__ == "__main__":
    sys.exit(main())
