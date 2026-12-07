#!/usr/bin/env python3
"""Benchmark any OpenAI-compatible chat server (SGLang, vLLM, llama.cpp, Ollama, ...).

For each concurrency level it sends `--requests` streaming chat completions, `concurrency` at a
time, and reports:
  TTFT      time to first token (p50 / p95), what a user feels as "it started answering"
  tok/s/req generation speed of a single request
  total tok/s output tokens per second across all requests: the server's throughput
  wall      time for the whole batch

Standard library only.

  python3 bench/bench.py --url http://localhost:30000 --concurrency 1 4
  python3 bench/bench.py --url http://localhost:8000 --label vllm --json results/vllm.json
"""
import argparse
import json
import statistics
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

PROMPTS = [
    "Explain what a Kubernetes Deployment is.",
    "What does a Helm chart contain?",
    "Describe the difference between a container and a virtual machine.",
    "What is a readiness probe and why does it matter?",
    "Explain continuous batching in LLM serving.",
    "What is a KV cache in a transformer model?",
    "How does a Kubernetes Service route traffic to pods?",
    "Why would you pin a container image tag instead of using latest?",
]


def get_model(url: str) -> str:
    with urllib.request.urlopen(url + "/v1/models", timeout=10) as r:
        return json.load(r)["data"][0]["id"]


def one_request(url: str, model: str, prompt: str, max_tokens: int) -> dict:
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0.0,
        # Generate exactly max_tokens so every engine does the same amount of work.
        "ignore_eos": True,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    req = urllib.request.Request(url + "/v1/chat/completions", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    start = time.perf_counter()
    first = None
    tokens = 0
    with urllib.request.urlopen(req, timeout=600) as resp:
        for raw in resp:
            line = raw.decode().strip()
            if not line.startswith("data: ") or line == "data: [DONE]":
                continue
            chunk = json.loads(line[6:])
            if chunk.get("usage"):
                tokens = chunk["usage"].get("completion_tokens", tokens)
            for choice in chunk.get("choices", []):
                if (choice.get("delta") or {}).get("content") and first is None:
                    first = time.perf_counter() - start
    total = time.perf_counter() - start
    gen_time = total - (first or 0)
    return {"ttft": first or total, "total": total, "tokens": tokens,
            "tps": (tokens - 1) / gen_time if tokens > 1 and gen_time > 0 else 0.0}


def pct(values, p):
    values = sorted(values)
    k = (len(values) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(values) - 1)
    return values[lo] + (values[hi] - values[lo]) * (k - lo)


def run_level(url, model, concurrency, requests, max_tokens):
    lock = threading.Lock()
    results = []

    def task(i):
        r = one_request(url, model, PROMPTS[i % len(PROMPTS)], max_tokens)
        with lock:
            results.append(r)

    start = time.perf_counter()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        list(pool.map(task, range(requests)))
    wall = time.perf_counter() - start
    ttfts = [r["ttft"] for r in results]
    return {
        "concurrency": concurrency,
        "requests": requests,
        "ttft_p50": statistics.median(ttfts),
        "ttft_p95": pct(ttfts, 0.95),
        "tps_per_request": statistics.mean(r["tps"] for r in results),
        "total_tps": sum(r["tokens"] for r in results) / wall,
        "wall": wall,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default="http://localhost:30000", help="server base URL (default: %(default)s)")
    ap.add_argument("--model", help="model id (default: first from /v1/models)")
    ap.add_argument("--concurrency", type=int, nargs="+", default=[1, 4], help="levels (default: 1 4)")
    ap.add_argument("--requests", type=int, default=8, help="requests per level (default: %(default)s)")
    ap.add_argument("--max-tokens", type=int, default=128, help="tokens per reply (default: %(default)s)")
    ap.add_argument("--label", default="", help="name for this run, e.g. sglang-cpu")
    ap.add_argument("--json", help="also write results to this file")
    args = ap.parse_args()

    url = args.url.rstrip("/")
    model = args.model or get_model(url)
    label = args.label or url
    print("benchmarking {} ({}) with {}-token replies".format(label, model, args.max_tokens))
    print("warm-up ...", flush=True)
    one_request(url, model, "Say hello.", 16)

    rows = []
    for c in args.concurrency:
        print("concurrency {} ...".format(c), flush=True)
        rows.append(run_level(url, model, c, max(args.requests, c), args.max_tokens))

    print("\n| concurrency | TTFT p50 | TTFT p95 | tok/s per request | total tok/s | wall |")
    print("|---|---|---|---|---|---|")
    for r in rows:
        print("| {concurrency} | {ttft_p50:.2f} s | {ttft_p95:.2f} s | {tps_per_request:.1f} | "
              "{total_tps:.1f} | {wall:.1f} s |".format(**r))
    if args.json:
        with open(args.json, "w") as fh:
            json.dump({"label": label, "url": url, "model": model, "max_tokens": args.max_tokens,
                       "results": rows}, fh, indent=2)
        print("\nwrote " + args.json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
