"""Stage-2 Local Small AI Judge + Mandatory Two-Stage Gatekeeper.

Flow for every domain (01-10):
  1. Stage-1 Passive Bot (`SmartJudgeBot`): fast deterministic heuristic & anti-spam.
     Low-star / unknown repos are NOT killed if they carry real code or strong
     domain keyword density (`hidden_gem_candidate`).
  2. Stage-2 Local Small AI Judge (`LocalAIJudge` via Ollama, e.g. `qwen2.5:1.5b`):
     adaptive, domain-aware boolean checklist scored deterministically in Python.
     Ignores stars/popularity completely and samples head + code blocks + middle.
  3. Strict fail-closed gate: content is accepted ONLY when AI approves.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
DEFAULT_MODEL = os.environ.get("AI_JUDGE_MODEL", "qwen2.5:1.5b")

JUDGE_SYSTEM_PROMPT = """Evaluate whether the document contains strong technical value for the specified domain knowledge base.
Ignore author fame, repository stars, or age. Judge ONLY the technical substance shown in the excerpt.
For cybersecurity domains, secure development topics (input validation, compiler/toolchain hardening, business logic flaws, authentication/SSH logging, detection rules) count as matches_domain_topic: true.
Reply ONLY with a JSON object matching these exact keys:
{
  "matches_domain_topic": true or false,
  "has_deep_technical_substance": true or false,
  "has_actionable_code_or_spec": true or false,
  "has_non_generic_insight": true or false,
  "is_spam_or_marketing_filler": true or false,
  "is_empty_or_trivial_stub": true or false,
  "reason": "one short factual sentence explaining why"
}

Check each field independently based only on the excerpt."""


def build_adaptive_excerpt(content: str, max_chars: int = 2400) -> str:
    """Sample head, up to 2 substantive fenced code blocks, and tail so buried
    technical substance ('daging') is visible to small-context CPU judge models."""
    text = content.strip()
    if len(text) <= max_chars:
        return text

    head_budget = 800
    code_budget = 950
    tail_budget = max_chars - head_budget - code_budget

    parts = [text[:head_budget].rstrip()]

    blocks = re.findall(r"```[a-zA-Z0-9_-]*\n.*?```", text, re.DOTALL)
    picked_code: List[str] = []
    used_code = 0
    for b in blocks:
        b_clean = b.strip()
        if len(b_clean) < 40:
            continue
        snippet = b_clean[:460]
        if used_code + len(snippet) > code_budget:
            break
        picked_code.append(snippet)
        used_code += len(snippet)
        if len(picked_code) >= 2:
            break

    if picked_code:
        parts.append("[CODE SAMPLES]\n" + "\n\n".join(picked_code))

    if tail_budget > 120:
        parts.append("[ADDITIONAL SECTION]\n" + text[-tail_budget:].lstrip())

    return "\n\n".join(parts)[:max_chars]


class LocalAIJudge:
    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        ollama_url: str = DEFAULT_OLLAMA_URL,
        accept_threshold: int = 70,
        timeout: int = 90,
        max_chars: int = 2400,
        domain_label: str = "Technical Security & Engineering",
        domain_keywords: Optional[List[str]] = None,
    ) -> None:
        self.model = model
        self.ollama_url = ollama_url.rstrip("/")
        self.accept_threshold = accept_threshold
        self.timeout = timeout
        self.max_chars = max_chars
        self.domain_label = domain_label
        self.domain_keywords = (domain_keywords or [])[:12]

    def is_available(self) -> Tuple[bool, str]:
        try:
            req = urllib.request.Request(f"{self.ollama_url}/api/tags", method="GET")
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            models = [m.get("name", "") for m in data.get("models", [])]
            if any(m == self.model or m.startswith(self.model + ":") for m in models):
                return True, f"Ollama ready with {self.model}"
            return False, f"Ollama running, but model '{self.model}' not pulled. Available: {models}"
        except Exception as exc:
            return False, f"Ollama unreachable at {self.ollama_url}: {exc}"

    def _score_checklist(self, parsed: Dict[str, Any]) -> int:
        if bool(parsed.get("is_spam_or_marketing_filler", False)):
            return 0
        if bool(parsed.get("is_empty_or_trivial_stub", False)):
            return 0
        if not bool(parsed.get("matches_domain_topic", False)):
            return 0
        score = 20
        if bool(parsed.get("has_deep_technical_substance", False)):
            score += 25
        if bool(parsed.get("has_actionable_code_or_spec", False)):
            score += 25
        if bool(parsed.get("has_non_generic_insight", False)):
            score += 30
        return score

    def evaluate(
        self,
        title: str,
        content: str,
        source_type: str = "document",
        stage1_score: int = 0,
        domain_label: Optional[str] = None,
    ) -> Tuple[bool, int, Dict[str, Any]]:
        excerpt = build_adaptive_excerpt(content, self.max_chars)
        label = domain_label or self.domain_label
        kw_str = ", ".join(self.domain_keywords) if self.domain_keywords else "general technical depth"

        user_prompt = (
            f"Target Domain: {label}\n"
            f"Key Domain Terms: {kw_str}\n"
            f"Source Type: {source_type}\n"
            f"Title: {title}\n\n"
            f"Excerpt:\n{excerpt}"
        )

        payload = {
            "model": self.model,
            "stream": False,
            "keep_alive": "2m",
            "format": "json",
            "options": {
                "temperature": 0.0,
                "num_predict": 240,
            },
            "messages": [
                {"role": "system", "content": JUDGE_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
        }

        try:
            req = urllib.request.Request(
                f"{self.ollama_url}/api/chat",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = json.loads(resp.read().decode("utf-8", "replace"))
            msg = (raw.get("message") or {}).get("content", "").strip()
            parsed = json.loads(msg)

            score = self._score_checklist(parsed)
            reason = str(parsed.get("reason", "")).strip()[:240]
            accepted = score >= self.accept_threshold
            verdict = "ACCEPT" if accepted else "REJECT"

            return accepted, score, {
                "verdict": verdict,
                "score": score,
                "threshold": self.accept_threshold,
                "checklist": {
                    "matches_domain_topic": bool(parsed.get("matches_domain_topic", False)),
                    "has_deep_technical_substance": bool(parsed.get("has_deep_technical_substance", False)),
                    "has_actionable_code_or_spec": bool(parsed.get("has_actionable_code_or_spec", False)),
                    "has_non_generic_insight": bool(parsed.get("has_non_generic_insight", False)),
                    "is_spam_or_marketing_filler": bool(parsed.get("is_spam_or_marketing_filler", False)),
                    "is_empty_or_trivial_stub": bool(parsed.get("is_empty_or_trivial_stub", False)),
                },
                "reason": reason,
                "model": self.model,
            }
        except (urllib.error.URLError, json.JSONDecodeError, ValueError, TimeoutError) as exc:
            return False, 0, {
                "verdict": "REJECT",
                "score": 0,
                "threshold": self.accept_threshold,
                "reason": f"AI judge error (fail-closed): {exc}",
                "model": self.model,
            }


class TwoStageJudge:
    """Drop-in replacement for `SmartJudgeBot` enforcing mandatory AI approval
    with adaptive hidden-gem forwarding for low-star high-substance content."""

    def __init__(
        self,
        bot_judge: Any,
        config: Dict[str, Any],
        ai_judge: Optional[LocalAIJudge] = None,
        require_ai_judge: Optional[bool] = None,
        queue_path: Optional[str] = None,
    ) -> None:
        self.bot_judge = bot_judge
        self.config = config
        self.domain_id = config.get("domain_id", "default_domain")
        self.domain_label = config.get("domain_label", self.domain_id)
        self.accept_threshold = int(config.get("accept_threshold", 75))
        self.ai_threshold = int(config.get("ai_judge_threshold", 70))
        self.allow_hidden_gem = bool(config.get("allow_hidden_gem_to_ai", True))
        self.require_ai_judge = (
            bool(config.get("require_ai_judge", True))
            if require_ai_judge is None
            else require_ai_judge
        )
        self.queue_path = queue_path
        # Forward attributes expected by crawler_engine.py
        self.recency_sensitive = getattr(bot_judge, "recency_sensitive", True)
        self.min_word_count = getattr(bot_judge, "min_word_count", 100)

        kw_keys = list((config.get("technical_keywords") or {}).keys())
        self.ai_judge = ai_judge or LocalAIJudge(
            model=config.get("ai_judge_model", DEFAULT_MODEL),
            accept_threshold=self.ai_threshold,
            domain_label=self.domain_label,
            domain_keywords=kw_keys,
        )

    def _is_hidden_gem_candidate(self, s1_reasons: List[str], content: str) -> bool:
        if not self.allow_hidden_gem:
            return False
        joined = " | ".join(s1_reasons).upper()
        if "PENALTI SPAM" in joined or "PENALTI NOOB" in joined or "TERLALU PENDEK" in joined:
            return False
        has_real_code = "BLOK KODE IMPLEMENTASI NYATA" in joined or "```" in content
        has_strong_terms = "TERMINOLOGI SPESIFIK" in joined
        return has_real_code or has_strong_terms

    def evaluate(
        self, title: str, content: str, metadata: Optional[Dict[str, Any]] = None
    ) -> Tuple[bool, int, List[str]]:
        meta = metadata or {}
        s1_ok, s1_score, s1_reasons = self.bot_judge.evaluate(
            title=title, content=content, metadata=meta
        )

        hidden_gem = False
        if not s1_ok:
            if self._is_hidden_gem_candidate(s1_reasons, content):
                hidden_gem = True
                s1_reasons = list(s1_reasons) + [
                    "ADAPTIVE: Lolos ke AI judge sebagai kandidat hidden-gem (mengabaikan popularitas/bintang)."
                ]
            else:
                return False, s1_score, s1_reasons

        if self.queue_path:
            os.makedirs(os.path.dirname(self.queue_path), exist_ok=True)
            queued = {
                "id": f"{self.domain_id}_{abs(hash(title + content[:200]))}",
                "domain": self.domain_id,
                "title": title,
                "summary": content[:280].replace("\n", " "),
                "content": content,
                "source_url": meta.get("url") or meta.get("source_url") or "",
                "metadata": {
                    **meta,
                    "stage1_score": s1_score,
                    "hidden_gem_candidate": hidden_gem,
                },
            }
            with open(self.queue_path, "a", encoding="utf-8") as qf:
                qf.write(json.dumps(queued, ensure_ascii=False) + "\n")
            return False, s1_score, [
                f"QUEUED_FOR_AI: Lolos Stage 1 (s1={s1_score}, hidden_gem={hidden_gem}) -> menunggu approval AI worker VPS.",
                *s1_reasons,
            ]

        if not self.require_ai_judge:
            return s1_ok, s1_score, s1_reasons

        source_type = meta.get("source_type") or ("github_repository" if meta.get("repo_name") else "document")
        ai_ok, ai_score, ai_meta = self.ai_judge.evaluate(
            title=title,
            content=content,
            source_type=source_type,
            stage1_score=s1_score,
        )

        # Attach structured verdicts into metadata when caller passes a mutable dict
        if isinstance(metadata, dict):
            metadata["stage1_score"] = s1_score
            metadata["hidden_gem_candidate"] = hidden_gem
            metadata["ai_judge_score"] = ai_score
            metadata["ai_judge_verdict"] = ai_meta["verdict"]
            metadata["ai_judge_model"] = ai_meta.get("model")
            metadata["ai_judge_reason"] = ai_meta.get("reason", "")

        label = "DITERIMA" if ai_ok else "DITOLAK"
        tag = " [HIDDEN-GEM]" if (ai_ok and hidden_gem) else ""
        combined_reasons = [
            f"Keputusan 2-Tahap: {label}{tag} (Stage1={s1_score}, AI={ai_score}/{self.ai_threshold}) — {ai_meta.get('reason', '')}",
            *s1_reasons,
        ]
        return ai_ok, ai_score, combined_reasons
