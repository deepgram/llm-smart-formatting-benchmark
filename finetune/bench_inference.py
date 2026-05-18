"""Concurrency-ramp inference benchmark for v3 fine-tunes on Together.

Per model:
  1. Read finetune/runs/<model>/endpoint_info.json
  2. Start endpoint if STOPPED, wait until serving
  3. For concurrency level in 1..20:
       - 10s warmup (discarded)
       - 60s steady-state OR 300 completed requests, whichever first
       - Compute p50/p90/p99 latency, TTFT, RPS, tokens/sec
  4. Early-exit if p50 > 5x baseline (level=1) OR error-rate > 50%
  5. Stop endpoint (default) when done
  6. Emit bench_<model>.csv (per-level summary) + bench_<model>_raw.csv

Workload: cycles deterministically through finetune/data/eval.csv. max_tokens=1024,
temperature=0.0 — same as the accuracy eval, so the latency we measure is on the
same distribution.

Usage:
    uv run python -m finetune.bench_inference --models all
    uv run python -m finetune.bench_inference --models gemma-3-270m-v3
    uv run python -m finetune.bench_inference --models gemma-3-270m-v3 --max-level 8 --keep
"""

from __future__ import annotations

import asyncio
import csv
import datetime as dt
import json
import statistics
import time
from dataclasses import dataclass, field
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from finetune.dataset import Row
from finetune.main import RESULTS_ROOT, _load_dotenv, _read_rows_from_eval_csv
from finetune.prompts import build_messages

_load_dotenv()

console = Console()
app = typer.Typer(add_completion=False)


REPO_ROOT = Path(__file__).resolve().parent.parent
RUNS_ROOT = Path(__file__).resolve().parent / "runs"
BENCH_ROOT = Path(__file__).resolve().parent / "bench"
DEFAULT_EVAL_CSV = Path(__file__).resolve().parent / "data" / "eval.csv"

V3_MODELS = [
    "gemma-3-270m-v3",
    "gemma-3-1b-v3",
    "llama-3.2-3b-v3",
    "qwen3-8b-v3",
    "qwen3.5-9b-v3",
]


# ---------------- per-request record ----------------


@dataclass
class ReqResult:
    level: int
    phase: str                 # "warmup" or "measure"
    started_at: float          # perf_counter
    finished_at: float
    first_token_at: float | None
    tokens_in: int
    tokens_out: int
    error: str
    sample_id: str

    @property
    def latency_ms(self) -> float:
        return (self.finished_at - self.started_at) * 1000.0

    @property
    def ttft_ms(self) -> float | None:
        if self.first_token_at is None:
            return None
        return (self.first_token_at - self.started_at) * 1000.0


# ---------------- single request ----------------


def _one_request_sync(client, together_model: str, row: Row, max_tokens: int) -> ReqResult:
    messages = build_messages(row.input_text, row.formatting_prompt)
    started = time.perf_counter()
    finished = started
    first_token: float | None = None
    tokens_in = 0
    tokens_out = 0
    error = ""
    try:
        stream = client.chat.completions.create(
            model=together_model,
            messages=messages,
            max_tokens=max_tokens,
            temperature=0.0,
            stream=True,
            chat_template_kwargs={"enable_thinking": False},
        )
        for chunk in stream:
            choices = getattr(chunk, "choices", None) or []
            if choices:
                delta = getattr(choices[0], "delta", None)
                content = getattr(delta, "content", None) if delta else None
                if content and first_token is None:
                    first_token = time.perf_counter()
            usage = getattr(chunk, "usage", None)
            if usage is not None:
                tokens_in = int(getattr(usage, "prompt_tokens", 0) or 0)
                tokens_out = int(getattr(usage, "completion_tokens", 0) or 0)
        finished = time.perf_counter()
    except Exception as e:  # noqa: BLE001
        finished = time.perf_counter()
        error = f"{type(e).__name__}: {e}"
    return ReqResult(
        level=0,
        phase="",
        started_at=started,
        finished_at=finished,
        first_token_at=first_token,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        error=error,
        sample_id=row.sample_id,
    )


# ---------------- closed-loop driver ----------------


async def _run_level(
    client,
    together_model: str,
    rows: list[Row],
    level: int,
    *,
    warmup_s: float,
    measure_s: float,
    measure_cap: int,
    max_tokens: int,
    row_cursor: list[int],
) -> tuple[list[ReqResult], list[ReqResult]]:
    """Closed-loop: keep `level` requests in flight. Returns (warmup, measure) records.

    Phases switch on wall-clock: phase=warmup for first warmup_s, then measure until
    measure_s elapsed OR measure_cap completed requests recorded.
    """
    warmup: list[ReqResult] = []
    measure: list[ReqResult] = []

    started_at = time.perf_counter()
    warmup_until = started_at + warmup_s
    measure_until = warmup_until + measure_s

    stop = asyncio.Event()

    def _next_row() -> Row:
        idx = row_cursor[0] % len(rows)
        row_cursor[0] += 1
        return rows[idx]

    async def worker() -> None:
        while not stop.is_set():
            now = time.perf_counter()
            if now >= measure_until or len(measure) >= measure_cap:
                stop.set()
                return
            row = _next_row()
            res = await asyncio.to_thread(_one_request_sync, client, together_model, row, max_tokens)
            res.level = level
            # Classify by request *start* time so a request straddling the boundary
            # gets attributed to the phase it began in.
            if res.started_at < warmup_until:
                res.phase = "warmup"
                warmup.append(res)
            else:
                res.phase = "measure"
                measure.append(res)
                if len(measure) >= measure_cap:
                    stop.set()
                    return

    workers = [asyncio.create_task(worker()) for _ in range(level)]
    try:
        await asyncio.wait_for(asyncio.gather(*workers, return_exceptions=True), timeout=warmup_s + measure_s + 30.0)
    except asyncio.TimeoutError:
        stop.set()
        for w in workers:
            w.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
    return warmup, measure


# ---------------- summarization ----------------


def _summarize(level: int, measure: list[ReqResult], measure_s_actual: float) -> dict:
    ok = [r for r in measure if not r.error]
    errs = [r for r in measure if r.error]
    if not ok:
        return {
            "level": level,
            "completed": 0,
            "errors": len(errs),
            "p50_ms": "",
            "p90_ms": "",
            "p99_ms": "",
            "mean_ms": "",
            "ttft_p50_ms": "",
            "ttft_p90_ms": "",
            "rps": "",
            "tokens_per_sec_out": "",
            "mean_tokens_out": "",
            "measure_s": round(measure_s_actual, 2),
        }
    lats = sorted(r.latency_ms for r in ok)
    ttfts = sorted(r.ttft_ms for r in ok if r.ttft_ms is not None)
    total_tokens_out = sum(r.tokens_out for r in ok)
    return {
        "level": level,
        "completed": len(ok),
        "errors": len(errs),
        "p50_ms": int(_pct(lats, 0.50)),
        "p90_ms": int(_pct(lats, 0.90)),
        "p99_ms": int(_pct(lats, 0.99)),
        "mean_ms": int(statistics.fmean(lats)),
        "ttft_p50_ms": int(_pct(ttfts, 0.50)) if ttfts else "",
        "ttft_p90_ms": int(_pct(ttfts, 0.90)) if ttfts else "",
        "rps": round(len(ok) / measure_s_actual, 2) if measure_s_actual > 0 else "",
        "tokens_per_sec_out": round(total_tokens_out / measure_s_actual, 1) if measure_s_actual > 0 else "",
        "mean_tokens_out": round(statistics.fmean(r.tokens_out for r in ok), 1),
        "measure_s": round(measure_s_actual, 2),
    }


def _pct(sorted_xs: list[float], q: float) -> float:
    if not sorted_xs:
        return 0.0
    if len(sorted_xs) == 1:
        return sorted_xs[0]
    # nearest-rank
    k = max(0, min(len(sorted_xs) - 1, int(round(q * (len(sorted_xs) - 1)))))
    return sorted_xs[k]


# ---------------- writers ----------------


SUMMARY_FIELDS = [
    "level", "completed", "errors",
    "p50_ms", "p90_ms", "p99_ms", "mean_ms",
    "ttft_p50_ms", "ttft_p90_ms",
    "rps", "tokens_per_sec_out", "mean_tokens_out",
    "measure_s",
]

RAW_FIELDS = [
    "level", "phase", "sample_id",
    "latency_ms", "ttft_ms",
    "tokens_in", "tokens_out",
    "error",
]


def _append_summary(path: Path, row: dict) -> None:
    new = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=SUMMARY_FIELDS)
        if new:
            w.writeheader()
        w.writerow(row)


def _append_raw(path: Path, recs: list[ReqResult]) -> None:
    new = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=RAW_FIELDS)
        if new:
            w.writeheader()
        for r in recs:
            w.writerow({
                "level": r.level,
                "phase": r.phase,
                "sample_id": r.sample_id,
                "latency_ms": round(r.latency_ms, 1),
                "ttft_ms": round(r.ttft_ms, 1) if r.ttft_ms is not None else "",
                "tokens_in": r.tokens_in,
                "tokens_out": r.tokens_out,
                "error": r.error,
            })


# ---------------- endpoint lifecycle ----------------


def _ensure_endpoint_ready(
    model_id: str,
    *,
    endpoint_id: str | None,
    model_name: str,
    hardware: str,
    display_name: str,
    info_path: Path,
    timeout_s: int = 1800,
    poll_s: int = 15,
) -> tuple[str, str, str]:
    """Resolve to a serving endpoint. Returns (endpoint_id, routing_name, hardware).

    If endpoint_id is stale/missing, create a fresh endpoint from (model_name, hardware)
    and rewrite endpoint_info.json so the next bench resumes from the live id.
    """
    from finetune.together_client import (
        _client,
        create_endpoint,
        retrieve_endpoint,
    )

    c = _client()
    cur = None
    if endpoint_id:
        try:
            cur = retrieve_endpoint(endpoint_id)
            console.print(f"  endpoint {endpoint_id}: state={cur.state} hardware={cur.hardware}")
        except Exception as e:  # noqa: BLE001
            console.print(f"[yellow]  could not retrieve {endpoint_id} ({type(e).__name__}: {e}); will create fresh.[/yellow]")
            cur = None

    if cur is None:
        console.print(f"  creating endpoint  model={model_name}  hardware={hardware}")
        ep = create_endpoint(
            model=model_name,
            hardware=hardware,
            display_name=display_name,
            inactive_timeout=10,
        )
        endpoint_id = ep.id
        console.print(f"  created {endpoint_id}")
        info_path.write_text(json.dumps({
            "id": endpoint_id,
            "name": ep.name,
            "model": ep.model,
            "hardware": ep.hardware,
            "display_name": display_name,
            "inactive_timeout": 10,
            "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            "run_id": f"bench-{model_id}",
        }, indent=2))
    elif cur.state == "STOPPED":
        console.print("  starting…")
        c.endpoints.update(endpoint_id, state="STARTED")

    deadline = time.time() + timeout_s
    last_state = ""
    while time.time() < deadline:
        info = retrieve_endpoint(endpoint_id)
        if info.state != last_state:
            console.print(f"  state={info.state}")
            last_state = info.state
        if info.state == "STARTED":
            try:
                c.chat.completions.create(
                    model=info.name or info.model,
                    messages=[{"role": "user", "content": "ok"}],
                    max_tokens=1,
                    temperature=0.0,
                )
                console.print(f"[green]  serving as {info.name}[/green]")
                return endpoint_id, (info.name or info.model), info.hardware
            except Exception as e:  # noqa: BLE001
                console.print(f"  not yet serving ({type(e).__name__}); retry in {poll_s}s")
        time.sleep(poll_s)
    raise RuntimeError(f"Endpoint {endpoint_id} did not become ready in {timeout_s}s")


# ---------------- per-model orchestration ----------------


@dataclass
class ModelTarget:
    model_id: str               # logical id, e.g. "gemma-3-270m-v3"
    endpoint_id: str            # may become stale; bench will recreate if so
    model_name: str             # ft model id, e.g. shawndhawan_cce0/...
    hardware: str               # SKU like "4x_nvidia_h100_80gb_sxm"
    display_name: str
    info_path: Path
    routing_name: str = ""      # set after start


def _load_target(model_id: str) -> ModelTarget:
    info_path = RUNS_ROOT / model_id / "endpoint_info.json"
    if not info_path.exists():
        raise FileNotFoundError(f"No endpoint_info.json at {info_path}")
    info = json.loads(info_path.read_text())
    return ModelTarget(
        model_id=model_id,
        endpoint_id=info.get("id", ""),
        model_name=info.get("model", ""),
        hardware=info.get("hardware", ""),
        display_name=info.get("display_name", f"bench-{model_id}"),
        info_path=info_path,
    )


def _bench_one_model(
    target: ModelTarget,
    rows: list[Row],
    *,
    max_level: int,
    warmup_s: float,
    measure_s: float,
    measure_cap: int,
    max_tokens: int,
    early_exit_ratio: float,
    keep: bool,
) -> None:
    from finetune.together_client import _client, stop_endpoint

    new_id, routing_name, hardware = _ensure_endpoint_ready(
        target.model_id,
        endpoint_id=target.endpoint_id,
        model_name=target.model_name,
        hardware=target.hardware,
        display_name=target.display_name,
        info_path=target.info_path,
    )
    target.endpoint_id = new_id
    target.routing_name = routing_name
    target.hardware = hardware

    client = _client()

    bench_dir = BENCH_ROOT / target.model_id
    bench_dir.mkdir(parents=True, exist_ok=True)
    summary_path = bench_dir / f"bench_{target.model_id}.csv"
    raw_path = bench_dir / f"bench_{target.model_id}_raw.csv"
    meta_path = bench_dir / f"bench_{target.model_id}_meta.json"

    # Fresh run: archive any prior files with a timestamp suffix.
    if summary_path.exists() or raw_path.exists():
        ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        archive = bench_dir / f"archive_{ts}"
        archive.mkdir(exist_ok=True)
        for p in (summary_path, raw_path, meta_path):
            if p.exists():
                p.rename(archive / p.name)

    meta = {
        "model_id": target.model_id,
        "endpoint_id": target.endpoint_id,
        "routing_name": routing_name,
        "hardware": hardware,
        "warmup_s": warmup_s,
        "measure_s": measure_s,
        "measure_cap": measure_cap,
        "max_tokens": max_tokens,
        "early_exit_ratio": early_exit_ratio,
        "n_eval_rows": len(rows),
        "started_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    meta_path.write_text(json.dumps(meta, indent=2))

    row_cursor = [0]
    baseline_p50: float | None = None
    peak_rps: float | None = None
    rps_regression_streak = 0       # consecutive levels with rps below 0.95 × peak
    p50_regression_streak = 0       # consecutive levels with p50 above early_exit_ratio × baseline
    REGRESSION_STREAK_LIMIT = 2     # require this many consecutive regressions to call saturation
    table = Table(title=f"bench {target.model_id} on {hardware}")
    table.add_column("lvl"); table.add_column("ok"); table.add_column("err")
    table.add_column("p50ms"); table.add_column("p90ms"); table.add_column("p99ms")
    table.add_column("ttft50"); table.add_column("rps"); table.add_column("tok/s")

    for level in range(1, max_level + 1):
        console.print(f"\n[bold]== level {level} ==[/bold]")
        t0 = time.perf_counter()
        warmup, measure = asyncio.run(_run_level(
            client, routing_name, rows, level,
            warmup_s=warmup_s, measure_s=measure_s, measure_cap=measure_cap,
            max_tokens=max_tokens, row_cursor=row_cursor,
        ))
        actual_s = max(0.001, time.perf_counter() - t0 - warmup_s)

        s = _summarize(level, measure, actual_s)
        _append_summary(summary_path, s)
        _append_raw(raw_path, warmup + measure)

        table.add_row(
            str(s["level"]), str(s["completed"]), str(s["errors"]),
            str(s["p50_ms"]), str(s["p90_ms"]), str(s["p99_ms"]),
            str(s["ttft_p50_ms"]), str(s["rps"]), str(s["tokens_per_sec_out"]),
        )
        console.print(table)

        # Early-exit logic
        if isinstance(s["completed"], int) and s["completed"] == 0:
            console.print("[red]  all-error level — stopping ramp.[/red]")
            break
        if isinstance(s["errors"], int) and isinstance(s["completed"], int):
            total = s["errors"] + s["completed"]
            if total > 0 and s["errors"] / total > 0.5:
                console.print(f"[red]  error rate {s['errors']}/{total} > 50% — stopping ramp.[/red]")
                break
        cur_p50 = float(s["p50_ms"]) if s["p50_ms"] != "" else None
        cur_rps = float(s["rps"]) if s["rps"] != "" else None
        if baseline_p50 is None and cur_p50 is not None:
            baseline_p50 = cur_p50
        if peak_rps is None or (cur_rps is not None and cur_rps > peak_rps):
            peak_rps = cur_rps

        # p50 regression: require sustained climb above threshold
        if baseline_p50 and cur_p50 and cur_p50 > early_exit_ratio * baseline_p50:
            p50_regression_streak += 1
            console.print(
                f"[yellow]  p50 {cur_p50:.0f}ms > {early_exit_ratio}× baseline "
                f"{baseline_p50:.0f}ms ({p50_regression_streak}/{REGRESSION_STREAK_LIMIT})[/yellow]"
            )
        else:
            p50_regression_streak = 0

        # rps regression: require sustained drop below 0.95 × peak. Only count
        # after we've ramped a few levels — early concurrency steps are noisy.
        if level >= 4 and cur_rps is not None and peak_rps and cur_rps < peak_rps * 0.95:
            rps_regression_streak += 1
            console.print(
                f"[yellow]  rps {cur_rps:.2f} < 0.95× peak {peak_rps:.2f} "
                f"({rps_regression_streak}/{REGRESSION_STREAK_LIMIT})[/yellow]"
            )
        else:
            rps_regression_streak = 0

        if p50_regression_streak >= REGRESSION_STREAK_LIMIT:
            console.print(f"[yellow]  p50 sustained above {early_exit_ratio}× baseline — stopping ramp.[/yellow]")
            break
        if rps_regression_streak >= REGRESSION_STREAK_LIMIT:
            console.print(f"[yellow]  rps regressed below peak for {REGRESSION_STREAK_LIMIT} levels — stopping ramp.[/yellow]")
            break

    # Stop endpoint when done
    try:
        if not keep:
            stop_endpoint(target.endpoint_id)
            console.print(f"[green]Stopped endpoint {target.endpoint_id}.[/green]")
        else:
            console.print(f"[yellow]Keeping endpoint {target.endpoint_id} running (--keep).[/yellow]")
    except Exception as e:  # noqa: BLE001
        console.print(f"[red]WARNING: stop failed: {e}[/red]")

    console.print(f"[green]Summary: {summary_path}[/green]")
    console.print(f"[green]Raw:     {raw_path}[/green]")


# ---------------- CLI ----------------


@app.command()
def main(
    models: str = typer.Option("all", "--models", help="Comma-separated, or 'all'."),
    eval_csv: Path = typer.Option(DEFAULT_EVAL_CSV, "--eval-csv"),
    max_level: int = typer.Option(20, "--max-level", help="Top concurrency to try."),
    warmup_s: float = typer.Option(5.0, "--warmup-s"),
    measure_s: float = typer.Option(25.0, "--measure-s"),
    measure_cap: int = typer.Option(2000, "--measure-cap", help="Max requests counted per level."),
    max_tokens: int = typer.Option(1024, "--max-tokens"),
    early_exit_ratio: float = typer.Option(5.0, "--early-exit-ratio", help="Stop ramp when p50 > N× baseline."),
    keep: bool = typer.Option(False, "--keep/--stop", help="Leave endpoint running after bench (default stops it)."),
) -> None:
    """Run a concurrency ramp against one or more v3 finetune endpoints."""
    if models.strip().lower() == "all":
        target_ids = V3_MODELS
    else:
        target_ids = [m.strip() for m in models.split(",") if m.strip()]
    for m in target_ids:
        if m not in V3_MODELS:
            console.print(f"[yellow]Note: '{m}' is not in V3_MODELS — proceeding anyway.[/yellow]")

    rows = _read_rows_from_eval_csv(eval_csv)
    console.print(f"Loaded {len(rows)} eval rows from {eval_csv}")

    BENCH_ROOT.mkdir(parents=True, exist_ok=True)

    for model_id in target_ids:
        console.print(f"\n[bold cyan]==== {model_id} ====[/bold cyan]")
        try:
            target = _load_target(model_id)
        except FileNotFoundError as e:
            console.print(f"[red]{e}[/red]")
            continue
        _bench_one_model(
            target, rows,
            max_level=max_level,
            warmup_s=warmup_s,
            measure_s=measure_s,
            measure_cap=measure_cap,
            max_tokens=max_tokens,
            early_exit_ratio=early_exit_ratio,
            keep=keep,
        )


if __name__ == "__main__":
    app()
