"""Two-stage ingestion pipeline for primary cybersecurity knowledge sources.

Pipeline order:
  1. Parse primary upstream repo (OWASP CheatSheetSeries, MITRE ATT&CK STIX, SigmaHQ).
  2. Stage-1 Passive Bot Judge (`SmartJudgeBot` heuristic + SHA-256 deduplication).
  3. Stage-2 Local Small AI Judge (`LocalAIJudge` via Ollama, e.g., qwen2.5:1.5b).
  4. Only items accepted by both stages enter the clean RAG JSONL dataset.
  5. Full decision trail written to `judge_audit.jsonl`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from core.ai_judge import DEFAULT_MODEL, DEFAULT_OLLAMA_URL, LocalAIJudge
from core.judge_engine import SmartJudgeBot

REPO_ROOT = Path(__file__).resolve().parent.parent
DOMAIN_ID = "10_security_knowledge_base"
DOMAIN_DIR = REPO_ROOT / "domains" / DOMAIN_ID
CONFIG_PATH = DOMAIN_DIR / "config.json"
OUT_DIR = DOMAIN_DIR / "data"
CLEAN_JSONL = OUT_DIR / f"{DOMAIN_ID}_clean.jsonl"
AUDIT_JSONL = OUT_DIR / "judge_audit.jsonl"
SOURCES_ROOT = Path("/opt/rag-sources")


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:64]


def iter_owasp_cheatsheets(base_dir: Path) -> Iterable[Dict[str, Any]]:
    cs_dir = base_dir / "cheatsheets"
    if not cs_dir.is_dir():
        return
    for md_path in sorted(cs_dir.glob("*.md")):
        if md_path.name.startswith("_"):
            continue
        raw = md_path.read_text(encoding="utf-8", errors="replace").strip()
        if not raw:
            continue
        first_h1 = re.search(r"^#\s+(.+)$", raw, re.MULTILINE)
        title = first_h1.group(1).strip() if first_h1 else md_path.stem.replace("_", " ")
        # Build concise summary from first substantive paragraph
        paras = [
            p.strip()
            for p in re.split(r"\n\s*\n", raw)
            if p.strip() and not p.strip().startswith("#") and not p.strip().startswith("```")
        ]
        summary = (paras[0] if paras else title)[:320].replace("\n", " ")
        yield {
            "id": f"sec_owasp_{slugify(md_path.stem)}",
            "domain": DOMAIN_ID,
            "title": f"OWASP Cheat Sheet: {title}",
            "summary": summary,
            "content": raw[:16000],
            "source_url": f"https://cheatsheetseries.owasp.org/cheatsheets/{md_path.stem}.html",
            "metadata": {
                "source_type": "owasp_cheatsheet",
                "repo_owner": "owasp",
                "repo_name": "OWASP/CheatSheetSeries",
                "stars": 28000,
                "file_path": str(md_path.relative_to(base_dir)),
            },
        }


def iter_mitre_attack(base_dir: Path) -> Iterable[Dict[str, Any]]:
    stix_path = base_dir / "enterprise-attack" / "enterprise-attack.json"
    if not stix_path.is_file():
        return
    bundle = json.loads(stix_path.read_text(encoding="utf-8", errors="replace"))
    objects = bundle.get("objects", [])

    # Map technique STIX IDs to their mitigations via relationship objects
    obj_by_id = {o["id"]: o for o in objects if "id" in o}
    mitigations_for: Dict[str, List[str]] = {}
    for o in objects:
        if o.get("type") == "relationship" and o.get("relationship_type") == "mitigates":
            src = obj_by_id.get(o.get("source_ref", ""))
            tgt_id = o.get("target_ref", "")
            if src and tgt_id and not src.get("revoked") and not src.get("x_mitre_deprecated"):
                mit_name = src.get("name", "")
                mit_desc = (src.get("description", "") or "").strip()
                if mit_name:
                    mitigations_for.setdefault(tgt_id, []).append(f"- **{mit_name}**: {mit_desc[:280]}")

    for o in objects:
        if o.get("type") != "attack-pattern":
            continue
        if o.get("revoked") or o.get("x_mitre_deprecated"):
            continue
        ext_refs = o.get("external_references", [])
        attack_id = ""
        url = ""
        for ref in ext_refs:
            if ref.get("source_name") == "mitre-attack":
                attack_id = ref.get("external_id", "")
                url = ref.get("url", "")
                break
        if not attack_id:
            continue

        name = o.get("name", "").strip()
        desc = (o.get("description", "") or "").strip()
        tactics = [p.get("phase_name", "") for p in o.get("kill_chain_phases", []) if p.get("phase_name")]
        platforms = o.get("x_mitre_platforms", [])
        detection = (o.get("x_mitre_detection", "") or "").strip()
        mits = mitigations_for.get(o["id"], [])[:8]

        parts = [
            f"# {attack_id}: {name}",
            f"**Tactics:** {', '.join(tactics) or 'N/A'}",
            f"**Platforms:** {', '.join(platforms) or 'N/A'}",
            f"## Description\n{desc}",
        ]
        if detection:
            parts.append(f"## Detection\n{detection}")
        if mits:
            parts.append("## Mitigations\n" + "\n".join(mits))

        content = "\n\n".join(parts)[:14000]
        summary = desc[:320].replace("\n", " ") if desc else f"MITRE ATT&CK {attack_id} {name}"
        yield {
            "id": f"sec_mitre_{slugify(attack_id)}",
            "domain": DOMAIN_ID,
            "title": f"MITRE ATT&CK {attack_id}: {name}",
            "summary": summary,
            "content": content,
            "source_url": url or f"https://attack.mitre.org/techniques/{attack_id.replace('.', '/')}/",
            "metadata": {
                "source_type": "mitre_attack_stix",
                "repo_owner": "mitre",
                "repo_name": "mitre/cti",
                "stars": 3800,
                "attack_id": attack_id,
                "tactics": tactics,
                "platforms": platforms,
            },
        }


def iter_sigma_rules(base_dir: Path) -> Iterable[Dict[str, Any]]:
    rules_dir = base_dir / "rules"
    if not rules_dir.is_dir():
        return
    for yml_path in sorted(rules_dir.rglob("*.yml")):
        raw = yml_path.read_text(encoding="utf-8", errors="replace").strip()
        if not raw or "detection:" not in raw:
            continue
        title_m = re.search(r"^title:\s*(.+)$", raw, re.MULTILINE)
        desc_m = re.search(r"^description:\s*(.+)$", raw, re.MULTILINE)
        level_m = re.search(r"^level:\s*(\S+)", raw, re.MULTILINE)
        status_m = re.search(r"^status:\s*(\S+)", raw, re.MULTILINE)
        if status_m and status_m.group(1).lower() == "deprecated":
            continue
        title = title_m.group(1).strip().strip("'\"") if title_m else yml_path.stem
        desc = desc_m.group(1).strip().strip("'\"") if desc_m else title
        level = level_m.group(1).strip() if level_m else "medium"
        if level not in ("high", "critical", "medium"):
            continue
        rel = str(yml_path.relative_to(base_dir))
        content = f"# Sigma Rule: {title}\n\n**Severity:** {level}\n**Path:** `{rel}`\n\n{desc}\n\n```yaml\n{raw[:8000]}\n```"
        yield {
            "id": f"sec_sigma_{slugify(yml_path.stem)}",
            "domain": DOMAIN_ID,
            "title": f"Sigma Rule ({level}): {title}",
            "summary": desc[:320],
            "content": content,
            "source_url": f"https://github.com/SigmaHQ/sigma/blob/master/{rel}",
            "metadata": {
                "source_type": "sigma_rule",
                "repo_owner": "sigmahq",
                "repo_name": "SigmaHQ/sigma",
                "stars": 8500,
                "severity": level,
                "file_path": rel,
            },
        }


def collect_candidates(sources: List[str], limit_per_source: Optional[int]) -> List[Dict[str, Any]]:
    mapping = {
        "owasp": (SOURCES_ROOT / "CheatSheetSeries", iter_owasp_cheatsheets),
        "mitre": (SOURCES_ROOT / "mitre-cti", iter_mitre_attack),
        "sigma": (SOURCES_ROOT / "sigma", iter_sigma_rules),
    }
    collected: List[Dict[str, Any]] = []
    for src in sources:
        if src not in mapping:
            print(f"[WARN] Unknown source '{src}', skipping", flush=True)
            continue
        src_dir, fn = mapping[src]
        if not src_dir.exists():
            print(f"[WARN] Source dir missing: {src_dir}, skipping", flush=True)
            continue
        count = 0
        for item in fn(src_dir):
            collected.append(item)
            count += 1
            if limit_per_source is not None and count >= limit_per_source:
                break
        print(f"[LOAD] {src}: {count} candidate items", flush=True)
    return collected


def load_existing_ids_and_hashes(path: Path) -> tuple[set[str], set[str]]:
    ids: set[str] = set()
    hashes: set[str] = set()
    if not path.is_file():
        return ids, hashes
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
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


def main() -> int:
    parser = argparse.ArgumentParser(description="Two-stage RAG ingestion (Passive Bot -> Local AI Judge)")
    parser.add_argument("--sources", default="owasp,mitre", help="Comma-separated: owasp,mitre,sigma")
    parser.add_argument("--limit-per-source", type=int, default=20, help="Max items per source (0 = all)")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Ollama judge model name")
    parser.add_argument("--ollama-url", default=DEFAULT_OLLAMA_URL, help="Ollama base URL")
    parser.add_argument("--ai-threshold", type=int, default=None, help="Override Stage-2 AI score threshold")
    parser.add_argument("--skip-ai", action="store_true", help="Run Stage-1 passive bot only (no AI judge)")
    args = parser.parse_args()

    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    bot_judge = SmartJudgeBot(config)
    ai_threshold = args.ai_threshold if args.ai_threshold is not None else int(config.get("ai_judge_threshold", 70))
    ai_judge = LocalAIJudge(
        model=args.model,
        ollama_url=args.ollama_url,
        accept_threshold=ai_threshold,
        domain_label=config.get("domain_label", "Primary Security Knowledge Base"),
        domain_keywords=list((config.get("technical_keywords") or {}).keys()),
    )

    if not args.skip_ai:
        ok, status_msg = ai_judge.is_available()
        if not ok:
            print(f"[ERROR] {status_msg}", file=sys.stderr)
            return 2
        print(f"[AI JUDGE] {status_msg} (threshold={ai_threshold})", flush=True)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    sources = [s.strip().lower() for s in args.sources.split(",") if s.strip()]
    limit = None if args.limit_per_source == 0 else args.limit_per_source
    candidates = collect_candidates(sources, limit)

    existing_ids, existing_hashes = load_existing_ids_and_hashes(CLEAN_JSONL)
    stats = {"total": len(candidates), "dup_skip": 0, "stage1_pass": 0, "stage1_reject": 0, "ai_accept": 0, "ai_reject": 0}

    with CLEAN_JSONL.open("a", encoding="utf-8") as clean_f, AUDIT_JSONL.open("a", encoding="utf-8") as audit_f:
        for idx, item in enumerate(candidates, 1):
            content_hash = hashlib.sha256(item["content"].encode("utf-8")).hexdigest()
            if item["id"] in existing_ids or content_hash in existing_hashes:
                stats["dup_skip"] += 1
                continue

            # STAGE 1: Passive Bot Heuristic Judge
            s1_ok, s1_score, s1_reasons = bot_judge.evaluate(item["title"], item["content"], item["metadata"])
            now = datetime.now(timezone.utc).isoformat()

            audit_entry: Dict[str, Any] = {
                "timestamp": now,
                "id": item["id"],
                "title": item["title"],
                "source_type": item["metadata"]["source_type"],
                "stage1_pass": s1_ok,
                "stage1_score": s1_score,
                "stage1_reasons": s1_reasons[:5],
            }

            if not s1_ok:
                stats["stage1_reject"] += 1
                audit_entry["final_verdict"] = "REJECT_STAGE1"
                audit_f.write(json.dumps(audit_entry, ensure_ascii=False) + "\n")
                audit_f.flush()
                print(f"[{idx}/{len(candidates)}] S1 REJECT ({s1_score}): {item['id']}", flush=True)
                continue

            stats["stage1_pass"] += 1

            # STAGE 2: Local Small AI Judge
            if args.skip_ai:
                ai_ok = True
                ai_score = s1_score
                ai_meta = {"verdict": "SKIPPED_AI", "score": s1_score, "reason": "Stage-2 skipped by flag", "model": "none"}
            else:
                ai_ok, ai_score, ai_meta = ai_judge.evaluate(
                    item["title"], item["content"], item["metadata"]["source_type"], s1_score
                )

            audit_entry["stage2"] = ai_meta
            audit_entry["final_verdict"] = "ACCEPTED" if ai_ok else "REJECT_STAGE2_AI"
            audit_f.write(json.dumps(audit_entry, ensure_ascii=False) + "\n")
            audit_f.flush()

            if not ai_ok:
                stats["ai_reject"] += 1
                print(f"[{idx}/{len(candidates)}] S2 AI REJECT (s1={s1_score}, ai={ai_score}): {item['id']} — {ai_meta.get('reason','')}", flush=True)
                continue

            stats["ai_accept"] += 1
            record = {
                "id": item["id"],
                "domain": DOMAIN_ID,
                "title": item["title"],
                "summary": item["summary"],
                "content": item["content"],
                "source_url": item["source_url"],
                "created_at": now,
                "metadata": {
                    **item["metadata"],
                    "sha256": content_hash,
                    "judge_score": s1_score,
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
            existing_ids.add(item["id"])
            existing_hashes.add(content_hash)
            print(f"[{idx}/{len(candidates)}] ACCEPTED (s1={s1_score}, ai={ai_score}): {item['id']}", flush=True)

    print("\n=== SUMMARY ===")
    print(json.dumps(stats, indent=2))
    print(f"Clean dataset: {CLEAN_JSONL}")
    print(f"Audit log:     {AUDIT_JSONL}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
