"""Wake-on-ping Stage-2 AI Judge Worker & Local Queue Processor.

Architecture:
  Stage-1 Bot (crawler / GitHub Actions) -> writes Stage-1-passed items into
  `domains/<domain_id>/data/pending_ai.jsonl` -> pings VPS `/wake` (or timer).
  This worker wakes Ollama (`qwen2.5:1.5b`, auto-unloads after 2m idle),
  judges queued candidates with the domain's adaptive rubric, appends only
  AI-approved records into `domains/<domain_id>/data/<domain_id>_clean.jsonl`,
  and records full decisions into `domains/<domain_id>/data/judge_audit.jsonl`.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.ai_judge import DEFAULT_MODEL, DEFAULT_OLLAMA_URL, LocalAIJudge

REPO_ROOT = Path(__file__).resolve().parent.parent
DOMAINS_DIR = REPO_ROOT / "domains"
_WORKER_LOCK = threading.Lock()


def _load_existing(clean_path: Path) -> Tuple[set[str], set[str]]:
    ids: set[str] = set()
    hashes: set[str] = set()
    if not clean_path.is_file():
        return ids, hashes
    for line in clean_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            if rec.get("id"):
                ids.add(rec["id"])
            h = (rec.get("metadata") or {}).get("sha256")
            if h:
                hashes.add(h)
        except json.JSONDecodeError:
            continue
    return ids, hashes


def process_domain_queue(domain_dir: Path, ollama_url: str = DEFAULT_OLLAMA_URL) -> Dict[str, int]:
    pending_path = domain_dir / "data" / "pending_ai.jsonl"
    if not pending_path.is_file() or pending_path.stat().st_size == 0:
        return {"pending": 0, "accepted": 0, "rejected": 0, "dup": 0, "deferred": 0}

    cfg_path = domain_dir / "config.json"
    config = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
    domain_id = config.get("domain_id", domain_dir.name)
    ai_threshold = int(config.get("ai_judge_threshold", 70))

    ai_judge = LocalAIJudge(
        model=config.get("ai_judge_model", DEFAULT_MODEL),
        ollama_url=ollama_url,
        accept_threshold=ai_threshold,
        domain_label=config.get("domain_label", domain_id),
        domain_keywords=list((config.get("technical_keywords") or {}).keys()),
    )

    ok, msg = ai_judge.is_available()
    lines = [l.strip() for l in pending_path.read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()]
    if not ok:
        print(f"[WORKER] Ollama unavailable for {domain_id}: {msg} (keeping {len(lines)} queued)", flush=True)
        return {"pending": len(lines), "accepted": 0, "rejected": 0, "dup": 0, "deferred": len(lines)}

    out_dir = domain_dir / "data"
    out_dir.mkdir(parents=True, exist_ok=True)
    clean_path = out_dir / f"{domain_id}_clean.jsonl"
    audit_path = out_dir / "judge_audit.jsonl"

    existing_ids, existing_hashes = _load_existing(clean_path)
    stats = {"pending": len(lines), "accepted": 0, "rejected": 0, "dup": 0, "deferred": 0}
    remaining: List[str] = []

    with clean_path.open("a", encoding="utf-8") as clean_f, audit_path.open("a", encoding="utf-8") as audit_f:
        for raw_line in lines:
            try:
                item = json.loads(raw_line)
            except json.JSONDecodeError:
                continue

            rec_id = item.get("id", "")
            content = item.get("content", "")
            title = item.get("title", rec_id)
            meta = item.get("metadata") or {}
            content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()

            if rec_id in existing_ids or content_hash in existing_hashes:
                stats["dup"] += 1
                continue

            source_type = meta.get("source_type") or ("github_repository" if meta.get("repo_name") else "document")
            s1_score = int(meta.get("stage1_score", 0))
            ai_ok, ai_score, ai_meta = ai_judge.evaluate(
                title=title,
                content=content,
                source_type=source_type,
                stage1_score=s1_score,
            )

            # Retry later if Ollama itself errored transiently
            if str(ai_meta.get("reason", "")).startswith("AI judge error"):
                remaining.append(raw_line)
                stats["deferred"] += 1
                continue

            now = datetime.now(timezone.utc).isoformat()
            audit_entry: Dict[str, Any] = {
                "timestamp": now,
                "id": rec_id,
                "title": title,
                "source_type": source_type,
                "stage1_score": s1_score,
                "hidden_gem_candidate": bool(meta.get("hidden_gem_candidate", False)),
                "stage2": ai_meta,
                "final_verdict": "ACCEPTED" if ai_ok else "REJECT_STAGE2_AI",
            }
            audit_f.write(json.dumps(audit_entry, ensure_ascii=False) + "\n")
            audit_f.flush()

            if not ai_ok:
                stats["rejected"] += 1
                print(f"[WORKER REJECT] {domain_id} | {rec_id} (ai={ai_score}): {ai_meta.get('reason','')}", flush=True)
                continue

            stats["accepted"] += 1
            record = {
                "id": rec_id,
                "domain": domain_id,
                "title": title,
                "summary": item.get("summary") or content[:280].replace("\n", " "),
                "content": content,
                "source_url": item.get("source_url", ""),
                "created_at": item.get("created_at") or now,
                "metadata": {
                    **meta,
                    "sha256": content_hash,
                    "judge_verdict": "ACCEPTED",
                    "ai_judge_score": ai_score,
                    "ai_judge_verdict": ai_meta["verdict"],
                    "ai_judge_model": ai_meta.get("model"),
                    "ai_judge_reason": ai_meta.get("reason", ""),
                    "tier": "GOLD_CURATED_TWO_STAGE",
                },
            }
            clean_f.write(json.dumps(record, ensure_ascii=False) + "\n")
            clean_f.flush()
            existing_ids.add(rec_id)
            existing_hashes.add(content_hash)
            print(f"[WORKER ACCEPT] {domain_id} | {rec_id} (ai={ai_score})", flush=True)

    # Atomically rewrite pending queue with only deferred items
    tmp_path = pending_path.with_suffix(".jsonl.tmp")
    tmp_path.write_text("\n".join(remaining) + ("\n" if remaining else ""), encoding="utf-8")
    tmp_path.replace(pending_path)
    return stats


def process_all_queues(target_domain: Optional[str] = None, ollama_url: str = DEFAULT_OLLAMA_URL) -> Dict[str, Any]:
    if not _WORKER_LOCK.acquire(blocking=False):
        return {"status": "busy", "domains": {}}
    try:
        summary: Dict[str, Any] = {}
        for d in sorted(DOMAINS_DIR.iterdir()):
            if not d.is_dir():
                continue
            if target_domain and d.name != target_domain:
                continue
            st = process_domain_queue(d, ollama_url=ollama_url)
            if st["pending"] > 0:
                summary[d.name] = st
        return {"status": "ok", "domains": summary}
    finally:
        _WORKER_LOCK.release()


def serve_wake_webhook(host: str, port: int, token: str, ollama_url: str) -> None:
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: Dict[str, Any]) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path == "/health":
                self._send(200, {"ok": True, "service": "rag-ai-judge-worker"})
                return
            self._send(404, {"error": "not found"})

        def do_POST(self) -> None:
            if self.path != "/wake":
                self._send(404, {"error": "not found"})
                return
            if token:
                auth = self.headers.get("Authorization", "")
                expected = f"Bearer {token}"
                if not hmac.compare_digest(auth, expected):
                    self._send(401, {"error": "unauthorized"})
                    return
            length = int(self.headers.get("Content-Length", "0") or 0)
            target_domain = None
            if 0 < length <= 4096:
                try:
                    data = json.loads(self.rfile.read(length).decode("utf-8", "replace"))
                    target_domain = data.get("domain") or None
                except json.JSONDecodeError:
                    pass
            threading.Thread(
                target=process_all_queues,
                args=(target_domain, ollama_url),
                daemon=True,
            ).start()
            self._send(202, {"queued": True, "domain": target_domain or "all"})

        def log_message(self, fmt: str, *args: Any) -> None:
            print(f"[HTTP] {self.address_string()} - {fmt % args}", flush=True)

    print(f"[WAKE SERVER] Listening on http://{host}:{port} (auth={'on' if token else 'off'})", flush=True)
    HTTPServer((host, port), Handler).serve_forever()


def main() -> int:
    parser = argparse.ArgumentParser(description="RAG-MUNGIL wake-on-ping Stage-2 AI Judge Worker")
    parser.add_argument("--domain", default=None, help="Process only one domain ID")
    parser.add_argument("--ollama-url", default=DEFAULT_OLLAMA_URL, help="Ollama base URL")
    parser.add_argument("--serve", action="store_true", help="Run local /wake HTTP server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8790)
    args = parser.parse_args()

    if args.serve:
        token = os.environ.get("RAG_JUDGE_TOKEN", "")
        serve_wake_webhook(args.host, args.port, token, args.ollama_url)
        return 0

    result = process_all_queues(target_domain=args.domain, ollama_url=args.ollama_url)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
