"""
Deterministic offline self-healing analyzer for declarative MBT JSON models.

When a PureAXEngine assertion or action query breaks because a UI label or role
drifted (for example, "수색 종료" renamed to "수색 마치기"), this module scores
live CDP AXTree snapshots against the failed query, emits structured healing
proposals with sibling propagation, applies validated patches, produces unified
diffs, and persists redacted JSON/Markdown reports.

Works 100% deterministically offline with zero API keys. An optional LLM
tie-breaker activates only when both OND_PROBE_LLM_API_KEY and
OND_PROBE_LLM_BASE_URL are set in the environment (4s timeout via stdlib
urllib.request, silent fallback on any error).
"""
from __future__ import annotations

import copy
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import difflib
import json
import os
from pathlib import Path
import re
from typing import Any
import urllib.error
import urllib.request

from .ax_engine import AXNodeInfo, canon_role
from .config import REPORTS_DIR, _redact_obj, redact_sensitive

HEALING_DIR = REPORTS_DIR / "healing"

INTERACTIVE_ROLES: frozenset[str] = frozenset(
    {"button", "link", "tab", "menuitem", "switch", "checkbox", "radio"}
)
TEXT_ROLES: frozenset[str] = frozenset(
    {"heading", "statictext", "status", "alert"}
)

KOREAN_SYNONYM_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"종료", "마치기", "끝내기", "중단", "그만하기", "마치고"}),
    frozenset({"시민", "시민 1", "주민", "시작하기", "참여자", "일반"}),
    frozenset({"참여", "시작", "이어하기", "참가"}),
    frozenset({"신고", "전화", "연결", "112", "통화"}),
    frozenset({"닫기", "확인", "취소", "돌아가기", "뒤로"}),
    frozenset({"제보", "목격", "보내기", "제출", "알리기"}),
    frozenset({"저장", "완료", "마치고 저장하기"}),
    frozenset({"로그인", "시작하기", "인증"}),
)

_WHERE_ARRAY_RE = re.compile(
    r"^(?:states\.)?([^.]+)\.(required_ax|forbidden_ax)\[(\d+)\]$"
)
_WHERE_ACTION_RE = re.compile(
    r"^(?:states\.)?([^.]+)\.on\.([^.]+)\.action$"
)
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")
_NON_WORD_RE = re.compile(r"[^\w\s가-힣]+")
_REGEX_META_RE = re.compile(r"[\^$.*+?\[\]{}\\()]+")
_WS_RE = re.compile(r"\s+")

_NAME_KEYS = ("name", "name_contains", "name_regex")


@dataclass
class FailureContext:
    where: str
    state_name: str
    event_name: str | None
    failed_query: dict[str, Any]
    error_detail: str
    route: str
    ax_snapshot: list[dict[str, Any]]
    replay_id: str = ""


@dataclass
class HealingProposal:
    where: str
    state_name: str
    event_name: str | None
    old_query: dict[str, Any]
    new_query: dict[str, Any]
    matched_node: dict[str, Any]
    confidence: float
    reason: str
    candidates_top3: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _norm_text(text: str) -> str:
    cleaned = _NON_WORD_RE.sub(" ", text.lower())
    return _WS_RE.sub(" ", cleaned).strip()


def _clean_regex_text(pattern: str) -> str:
    # Expand simple alternations like (참여|이어) into spaces so tokens stay intact.
    expanded = re.sub(r"\(([^()]*)\)", lambda m: m.group(1).replace("|", " "), pattern)
    stripped = expanded.replace("|", " ")
    stripped = _REGEX_META_RE.sub(" ", stripped)
    return _WS_RE.sub(" ", stripped).strip()


def _extract_query_text(query: dict[str, Any]) -> str:
    for key in ("name", "name_contains"):
        val = query.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    regex_val = query.get("name_regex")
    if regex_val is not None and str(regex_val).strip():
        return _clean_regex_text(str(regex_val))
    return ""


def _char_bigrams(text: str) -> set[str]:
    compact = _WS_RE.sub("", text)
    if len(compact) < 2:
        return {compact} if compact else set()
    return {compact[i : i + 2] for i in range(len(compact) - 1)}


def _bigram_jaccard(a: str, b: str) -> float:
    sa = _char_bigrams(a)
    sb = _char_bigrams(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / float(len(sa | sb))


def _token_overlap(q_norm: str, c_norm: str) -> float:
    q_tokens = q_norm.split()
    c_tokens = c_norm.split()
    if not q_tokens or not c_tokens:
        return 0.0
    c_set = set(c_tokens)
    q_set = set(q_tokens)
    exact_hits = len(q_set & c_set)
    partial_hits = 0.0
    for qt in q_set - c_set:
        if any(qt in ct or ct in qt for ct in c_set if len(min(qt, ct, key=len)) >= 2):
            partial_hits += 0.5
    return min(1.0, (exact_hits + partial_hits) / float(len(q_set)))


def _synonym_bonus(q_norm: str, c_norm: str) -> tuple[float, list[str]]:
    if not q_norm or not c_norm:
        return 0.0, []
    q_tokens = set(q_norm.split())
    c_tokens = set(c_norm.split())
    matched_notes: list[str] = []
    best_bonus = 0.0

    for group in KOREAN_SYNONYM_GROUPS:
        q_hits = [term for term in group if _term_present(term, q_norm, q_tokens)]
        c_hits = [term for term in group if _term_present(term, c_norm, c_tokens)]
        if not q_hits or not c_hits:
            continue
        # Favor stronger phrase matches (e.g., "시민 1" over "시민") inside a group.
        q_best = max(q_hits, key=len)
        c_best = max(c_hits, key=len)
        if q_best != c_best:
            bonus = 0.22 + min(0.05, 0.02 * (len(c_best.split()) - 1))
            note = f"synonym({q_best}~{c_best})"
        else:
            bonus = 0.10
            note = f"synonym({q_best})"
        if bonus > best_bonus:
            best_bonus = bonus
        if note not in matched_notes:
            matched_notes.append(note)

    return min(0.28, best_bonus), matched_notes


def _term_present(term: str, norm_text: str, tokens: set[str]) -> bool:
    t_norm = _norm_text(term)
    if not t_norm:
        return False
    if " " in t_norm:
        return t_norm in norm_text
    if t_norm in tokens:
        return True
    # Allow Korean suffix attachments like "시민 1로 시작하기" or "마치고".
    return any(tok.startswith(t_norm) or (len(t_norm) >= 2 and t_norm in tok) for tok in tokens)


def _target_roles(query: dict[str, Any]) -> list[str]:
    raw_role = query.get("role")
    if not raw_role:
        return []
    if isinstance(raw_role, list):
        return [canon_role(r) for r in raw_role if r]
    return [canon_role(raw_role)]


def _role_family(role: str) -> str | None:
    if role in INTERACTIVE_ROLES:
        return "interactive"
    if role in TEXT_ROLES:
        return "text"
    return None


def _role_score(target_roles: list[str], node_role: str) -> tuple[float | None, str]:
    if not target_roles:
        return 0.20, "no role constraint (+0.20)"
    if node_role in target_roles:
        return 0.35, f"exact role '{node_role}' (+0.35)"
    node_fam = _role_family(node_role)
    if node_fam is not None:
        for tr in target_roles:
            if _role_family(tr) == node_fam:
                return 0.20, f"same role family '{node_fam}' ({tr}->{node_role}, +0.20)"
    return None, "incompatible role"


def _build_new_query(old_query: dict[str, Any], matched_node: dict[str, Any]) -> dict[str, Any]:
    new_q = copy.deepcopy(old_query)
    for k in _NAME_KEYS:
        new_q.pop(k, None)
    new_q["name"] = str(matched_node.get("name") or "")

    matched_role = canon_role(matched_node.get("role", ""))
    if matched_role:
        old_roles = _target_roles(old_query)
        if not old_roles or matched_role not in old_roles or isinstance(old_query.get("role"), list):
            new_q["role"] = matched_role
    # Non-matching metadata (type, wait_ms, min_size, spec_ref, severity, states, within)
    # is preserved verbatim so touch-target checks like min_size are never relaxed.
    return new_q


def _query_stale_signature(query: dict[str, Any]) -> tuple[str, str, str] | None:
    if not isinstance(query, dict):
        return None
    roles = _target_roles(query)
    role_key = "|".join(sorted(roles))
    name = query.get("name")
    if name is not None and str(name).strip():
        return (role_key, "name", str(name).strip())
    name_contains = query.get("name_contains")
    if name_contains is not None and str(name_contains).strip():
        return (role_key, "name_contains", str(name_contains).strip())
    return None


def _parse_where(where: str) -> tuple[str, str, int | str] | None:
    """
    Parse a model query path into:
      - (state_name, "required_ax" | "forbidden_ax", index)
      - (state_name, "action", event_name)
    """
    m_arr = _WHERE_ARRAY_RE.match(where.strip())
    if m_arr:
        return (m_arr.group(1), m_arr.group(2), int(m_arr.group(3)))
    m_act = _WHERE_ACTION_RE.match(where.strip())
    if m_act:
        return (m_act.group(1), "action", m_act.group(2))
    return None


def _get_query_at(model: dict[str, Any], where: str) -> dict[str, Any] | None:
    parsed = _parse_where(where)
    if parsed is None:
        return None
    state_name, kind, key = parsed
    state_def = (model.get("states") or {}).get(state_name)
    if not isinstance(state_def, dict):
        return None
    if kind in ("required_ax", "forbidden_ax"):
        items = state_def.get(kind)
        if isinstance(items, list) and isinstance(key, int) and 0 <= key < len(items):
            q = items[key]
            return q if isinstance(q, dict) else None
        return None
    if kind == "action" and isinstance(key, str):
        tr = (state_def.get("on") or {}).get(key)
        if isinstance(tr, dict) and isinstance(tr.get("action"), dict):
            return tr["action"]
    return None


def _set_query_at(model: dict[str, Any], where: str, new_query: dict[str, Any]) -> bool:
    parsed = _parse_where(where)
    if parsed is None:
        return False
    state_name, kind, key = parsed
    state_def = (model.get("states") or {}).get(state_name)
    if not isinstance(state_def, dict):
        return False
    if kind in ("required_ax", "forbidden_ax"):
        items = state_def.get(kind)
        if isinstance(items, list) and isinstance(key, int) and 0 <= key < len(items):
            items[key] = copy.deepcopy(new_query)
            return True
        return False
    if kind == "action" and isinstance(key, str):
        tr = (state_def.get("on") or {}).get(key)
        if isinstance(tr, dict):
            tr["action"] = copy.deepcopy(new_query)
            return True
    return False


def _optional_llm_tiebreak(
    failure: FailureContext,
    top_candidates: list[dict[str, Any]],
) -> int | None:
    """
    Optional LLM tie-breaker activated only when both OND_PROBE_LLM_API_KEY and
    OND_PROBE_LLM_BASE_URL are set. Returns chosen 0-based index or None.
    """
    api_key = os.environ.get("OND_PROBE_LLM_API_KEY", "").strip()
    base_url = os.environ.get("OND_PROBE_LLM_BASE_URL", "").strip()
    if not api_key or not base_url or len(top_candidates) < 2:
        return None

    model_name = os.environ.get("OND_PROBE_LLM_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"
    endpoint = f"{base_url.rstrip('/')}/chat/completions"

    safe_failed = _redact_obj(failure.failed_query)
    safe_cands = _redact_obj(
        [
            {
                "index": i,
                "role": c["node"].get("role"),
                "name": c["node"].get("name"),
                "within": c["node"].get("within"),
                "score": c["confidence"],
            }
            for i, c in enumerate(top_candidates)
        ]
    )
    prompt = (
        "Choose the single best Accessibility Tree candidate index for the broken query.\n"
        f"Failed query: {json.dumps(safe_failed, ensure_ascii=False)}\n"
        f"Candidates: {json.dumps(safe_cands, ensure_ascii=False)}\n"
        'Reply with JSON only: {"index": <int>}'
    )
    payload = {
        "model": model_name,
        "temperature": 0,
        "max_tokens": 32,
        "messages": [
            {"role": "system", "content": "Return strict JSON with key 'index' only."},
            {"role": "user", "content": prompt},
        ],
    }
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=4) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        content = body["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        idx = int(parsed["index"])
        if 0 <= idx < len(top_candidates):
            return idx
    except (urllib.error.URLError, TimeoutError, KeyError, IndexError, ValueError, TypeError, json.JSONDecodeError):
        return None
    except Exception:  # noqa: BLE001
        return None
    return None


class SelfHealingAnalyzer:
    """Offline deterministic AX query self-healer with optional LLM tie-breaking."""

    INTERACTIVE_ROLES = INTERACTIVE_ROLES
    TEXT_ROLES = TEXT_ROLES
    SYNONYM_GROUPS = KOREAN_SYNONYM_GROUPS

    def __init__(self, *, tiebreak_margin: float = 0.08) -> None:
        self.tiebreak_margin = tiebreak_margin

    def _score_name(self, query_text: str, node_name: str) -> tuple[float, list[str]]:
        if not query_text:
            return 0.20, ["no name constraint (+0.20)"]
        q_norm = _norm_text(query_text)
        c_norm = _norm_text(node_name)
        if not q_norm or not c_norm:
            return 0.0, ["empty normalized name (+0.00)"]
        if q_norm == c_norm:
            return 0.45, ["exact normalized name (+0.45)"]

        seq_ratio = difflib.SequenceMatcher(None, q_norm, c_norm).ratio()
        bg_jacc = _bigram_jaccard(q_norm, c_norm)
        tok_ov = _token_overlap(q_norm, c_norm)

        containment = 0.0
        notes: list[str] = []
        if q_norm in c_norm:
            if c_norm.startswith(q_norm):
                containment = 0.34
                notes.append("prefix match (+0.34)")
            else:
                containment = 0.26
                notes.append("substring match (+0.26)")
        elif c_norm in q_norm and len(c_norm) >= 2:
            ratio = len(c_norm) / float(max(1, len(q_norm)))
            containment = 0.22 * ratio
            notes.append(f"reverse substring (+{containment:.2f})")

        syn_bonus, syn_notes = _synonym_bonus(q_norm, c_norm)
        notes.extend(syn_notes)

        base_sim = (0.35 * seq_ratio) + (0.20 * bg_jacc) + (0.25 * tok_ov)
        score = min(0.45, max(base_sim, containment) + (0.15 * base_sim if containment > 0 else 0.0) + syn_bonus)
        if syn_bonus == 0.0 and containment == 0.0:
            score = min(0.45, base_sim)

        summary = f"seq={seq_ratio:.2f}, bigram={bg_jacc:.2f}, tok={tok_ov:.2f}"
        if notes:
            summary += ", " + ", ".join(notes)
        return round(score, 4), [summary]

    def rank_candidates(self, failure: FailureContext) -> list[dict[str, Any]]:
        query = failure.failed_query or {}
        target_roles = _target_roles(query)
        query_text = _extract_query_text(query)
        if not query_text:
            return []
        require_enabled = failure.event_name is not None or str(query.get("type", "")) == "ax_click"
        req_within = query.get("within") if isinstance(query.get("within"), dict) else None

        ranked: list[dict[str, Any]] = []

        for node in failure.ax_snapshot or []:
            if not isinstance(node, dict):
                continue
            node_role = canon_role(node.get("role", ""))
            r_score, r_reason = _role_score(target_roles, node_role)
            if r_score is None:
                continue
            if require_enabled and (node.get("states") or {}).get("disabled") is True:
                continue
            node_name = str(node.get("name") or "").strip()
            if not node_name:
                continue
            landmark = node.get("within") or {}
            ancestors = [(canon_role(landmark.get("role")), landmark.get("name", ""))] if landmark else []
            candidate = AXNodeInfo("", None, node_role, node_name, states=node.get("states") or {}, ancestors=ancestors)
            # A proposed label must still satisfy the original landmark and state constraints.
            if not candidate.matches(_build_new_query(query, node)):
                continue
            reasons = [r_reason]
            if req_within is None:
                w_score = 0.10
                reasons.append("neutral within (+0.10)")
            else:
                w_score = 0.25
                reasons.append("exact within landmark (+0.25)")

            n_score, n_reasons = self._score_name(query_text, node_name)
            if n_score < 0.10:
                continue
            reasons.extend(n_reasons)

            total = max(0.0, min(0.99, r_score + w_score + n_score))
            ranked.append(
                {
                    "node": copy.deepcopy(node),
                    "confidence": round(total, 4),
                    "reason": "; ".join(reasons),
                }
            )

        ranked.sort(key=lambda item: (-item["confidence"], str(item["node"].get("name") or "")))
        return ranked

    def propose_for_failure(self, failure: FailureContext) -> HealingProposal | None:
        ranked = self.rank_candidates(failure)
        if not ranked:
            return None

        chosen_idx = 0
        if len(ranked) >= 2 and (ranked[0]["confidence"] - ranked[1]["confidence"]) <= self.tiebreak_margin:
            llm_idx = _optional_llm_tiebreak(failure, ranked[:3])
            if llm_idx is not None:
                chosen_idx = llm_idx

        best = ranked[chosen_idx]
        matched_node = best["node"]
        new_query = _build_new_query(failure.failed_query, matched_node)

        if new_query == failure.failed_query:
            return None

        reason = best["reason"]
        if chosen_idx != 0:
            reason += f"; LLM tie-break selected candidate #{chosen_idx}"

        top3 = [
            {
                "role": c["node"].get("role"),
                "name": c["node"].get("name"),
                "within": c["node"].get("within"),
                "confidence": c["confidence"],
                "reason": c["reason"],
            }
            for c in ranked[:3]
        ]

        return HealingProposal(
            where=failure.where,
            state_name=failure.state_name,
            event_name=failure.event_name,
            old_query=copy.deepcopy(failure.failed_query),
            new_query=new_query,
            matched_node=matched_node,
            confidence=best["confidence"],
            reason=reason,
            candidates_top3=top3,
        )

    def _propagate_siblings(
        self,
        proposals: list[HealingProposal],
        failure_wheres: set[str],
        model: dict[str, Any],
    ) -> list[HealingProposal]:
        states = model.get("states") or {}
        propagated: list[HealingProposal] = []

        for prop in proposals:
            state_def = states.get(prop.state_name)
            if not isinstance(state_def, dict):
                continue
            stale_sig = _query_stale_signature(prop.old_query)
            if stale_sig is None:
                continue

            # Scan required_ax in the same state.
            for idx, q in enumerate(state_def.get("required_ax") or []):
                sib_where = f"states.{prop.state_name}.required_ax[{idx}]"
                if sib_where == prop.where or sib_where in failure_wheres:
                    continue
                if any(q.get(k) != prop.old_query.get(k) for k in ("within", "states")):
                    continue
                if _query_stale_signature(q) != stale_sig:
                    continue
                sib_new = _build_new_query(q, prop.matched_node)
                propagated.append(
                    HealingProposal(
                        where=sib_where,
                        state_name=prop.state_name,
                        event_name=None,
                        old_query=copy.deepcopy(q),
                        new_query=sib_new,
                        matched_node=copy.deepcopy(prop.matched_node),
                        confidence=prop.confidence,
                        reason=f"propagated from {prop.where}; {prop.reason}",
                        candidates_top3=copy.deepcopy(prop.candidates_top3),
                    )
                )

            # Scan on.<event>.action in the same state.
            for ev_name, tr in (state_def.get("on") or {}).items():
                if not isinstance(tr, dict):
                    continue
                act = tr.get("action")
                if not isinstance(act, dict):
                    continue
                if act.get("type", "ax_click") != "ax_click":
                    continue
                sib_where = f"states.{prop.state_name}.on.{ev_name}.action"
                if sib_where == prop.where or sib_where in failure_wheres:
                    continue
                if any(act.get(k) != prop.old_query.get(k) for k in ("within", "states")):
                    continue
                if _query_stale_signature(act) != stale_sig:
                    continue
                if (prop.matched_node.get("states") or {}).get("disabled") is True:
                    continue
                sib_new = _build_new_query(act, prop.matched_node)
                propagated.append(
                    HealingProposal(
                        where=sib_where,
                        state_name=prop.state_name,
                        event_name=ev_name,
                        old_query=copy.deepcopy(act),
                        new_query=sib_new,
                        matched_node=copy.deepcopy(prop.matched_node),
                        confidence=prop.confidence,
                        reason=f"propagated from {prop.where}; {prop.reason}",
                        candidates_top3=copy.deepcopy(prop.candidates_top3),
                    )
                )

        return propagated

    def analyze(
        self,
        failures: list[FailureContext],
        model: dict[str, Any] | None = None,
    ) -> list[HealingProposal]:
        primary: list[HealingProposal] = []
        failure_wheres = {f.where for f in failures}
        for failure in failures:
            prop = self.propose_for_failure(failure)
            if prop is not None:
                primary.append(prop)

        all_proposals = list(primary)
        if isinstance(model, dict) and primary:
            all_proposals.extend(self._propagate_siblings(primary, failure_wheres, model))

        # Deduplicate by where, keeping the highest-confidence proposal.
        best_by_where: dict[str, HealingProposal] = {}
        for prop in all_proposals:
            prev = best_by_where.get(prop.where)
            if prev is None or prop.confidence > prev.confidence:
                best_by_where[prop.where] = prop

        return list(best_by_where.values())

    def apply_proposals(
        self,
        model: dict[str, Any],
        proposals: list[HealingProposal],
        *,
        min_confidence: float = 0.60,
    ) -> tuple[dict[str, Any], list[HealingProposal]]:
        from .mbt_runner import lint_model

        healed = copy.deepcopy(model)
        applied: list[HealingProposal] = []
        eligible = sorted(
            [p for p in proposals if p.confidence >= min_confidence],
            key=lambda p: -p.confidence,
        )

        # Deduplicate by where before applying.
        seen_wheres: set[str] = set()
        for prop in eligible:
            if prop.where in seen_wheres:
                continue
            prev_query = _get_query_at(healed, prop.where)
            if prev_query is None:
                continue
            snapshot_before = copy.deepcopy(prev_query)
            if not _set_query_at(healed, prop.where, prop.new_query):
                continue
            if lint_model(healed):
                _set_query_at(healed, prop.where, snapshot_before)
                continue
            seen_wheres.add(prop.where)
            applied.append(prop)

        return healed, applied

    def compute_unified_diff(
        self,
        old_model: dict[str, Any],
        new_model: dict[str, Any],
        *,
        from_label: str = "broken.json",
        to_label: str = "healed.json",
    ) -> str:
        old_lines = json.dumps(old_model, indent=2, ensure_ascii=False).splitlines(keepends=True)
        new_lines = json.dumps(new_model, indent=2, ensure_ascii=False).splitlines(keepends=True)
        diff = difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=from_label,
            tofile=to_label,
        )
        return "".join(diff)

    def save_review_copy(
        self, model: dict[str, Any], failures: list[FailureContext], *, out_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Produce an unverified, linted candidate without changing test verdicts or source files."""
        proposals = self.analyze(failures, model)
        healed, applied = self.apply_proposals(model, proposals)
        target = out_dir or HEALING_DIR
        target.mkdir(parents=True, exist_ok=True)
        candidate = ""
        if applied:
            filename = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f-healed.json")
            (target / filename).write_text(
                json.dumps(_redact_obj(healed), indent=2, ensure_ascii=False), encoding="utf-8"
            )
            candidate = f"healing/{filename}"
        json_path, md_path = self.save_healing_report(
            str(model.get("id", "mbt-model")), proposals, self.compute_unified_diff(model, healed),
            healed_model_path=candidate, out_dir=target,
        )
        return {
            "proposalCount": len(proposals), "appliedCount": len(applied),
            "jsonRelPath": f"healing/{json_path.name}", "mdRelPath": f"healing/{md_path.name}",
            "healedRelPath": candidate, "verifiedPass": None,
        }

    def save_healing_report(
        self,
        model_id: str,
        proposals: list[HealingProposal],
        diff_text: str,
        *,
        healed_model_path: str = "",
        verified_pass: bool | None = None,
        out_dir: Path | None = None,
    ) -> tuple[Path, Path]:
        target_dir = out_dir or HEALING_DIR
        target_dir.mkdir(parents=True, exist_ok=True)

        safe_id = _SAFE_ID_RE.sub("-", str(model_id or "model")).strip("-.")[:64] or "model"
        safe_id = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f-") + safe_id
        generated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

        raw_payload: dict[str, Any] = {
            "model_id": model_id,
            "generated_at": generated_at,
            "proposal_count": len(proposals),
            "healed_model_path": healed_model_path,
            "verified_pass": verified_pass,
            "proposals": [p.to_dict() for p in proposals],
            "diff": diff_text,
        }
        safe_payload = _redact_obj(raw_payload)

        json_path = target_dir / f"{safe_id}-healing.json"
        md_path = target_dir / f"{safe_id}-healing.md"
        latest_path = target_dir / "latest-healing.json"

        json_text = json.dumps(safe_payload, indent=2, ensure_ascii=False)
        json_path.write_text(json_text, encoding="utf-8")
        latest_path.write_text(json_text, encoding="utf-8")

        md_text = _render_healing_markdown(safe_payload)
        md_path.write_text(redact_sensitive(md_text), encoding="utf-8")
        return json_path, md_path


def _render_healing_markdown(payload: dict[str, Any]) -> str:
    model_id = str(payload.get("model_id", ""))
    generated_at = str(payload.get("generated_at", ""))
    verified = payload.get("verified_pass")
    verified_label = "N/A" if verified is None else ("PASS" if verified else "FAIL")
    healed_path = str(payload.get("healed_model_path", "")) or "(in-memory)"
    proposals = payload.get("proposals") or []
    diff_text = str(payload.get("diff") or "")

    lines = [
        f"# Self-Healing Report: {model_id}",
        "",
        f"- Generated at: `{generated_at}`",
        f"- Proposals: `{len(proposals)}`",
        f"- Healed model: `{healed_path}`",
        f"- Verification: `{verified_label}`",
        "",
        "## Proposals",
        "",
    ]
    if not proposals:
        lines.append("No healing proposals generated.")
        lines.append("")
    else:
        lines.append("| Where | Old Query | New Query | Confidence | Reason |")
        lines.append("| --- | --- | --- | --- | --- |")
        for p in proposals:
            where = str(p.get("where", "")).replace("|", "\\|")
            old_q = json.dumps(p.get("old_query", {}), ensure_ascii=False).replace("|", "\\|")
            new_q = json.dumps(p.get("new_query", {}), ensure_ascii=False).replace("|", "\\|")
            conf = float(p.get("confidence", 0.0))
            reason = str(p.get("reason", "")).replace("|", "\\|")
            lines.append(f"| `{where}` | `{old_q}` | `{new_q}` | {conf:.2f} | {reason} |")
        lines.append("")

    lines.extend(["## Unified Diff", ""])
    if diff_text.strip():
        lines.append("```diff")
        lines.append(diff_text.rstrip("\n"))
        lines.append("```")
    else:
        lines.append("(no diff)")
    lines.append("")
    return "\n".join(lines)


def list_recent_healing_reports(
    limit: int = 20,
    healing_dir: Path | None = None,
) -> list[dict[str, Any]]:
    target_dir = healing_dir or HEALING_DIR
    if not target_dir.exists():
        return []
    files = [
        p
        for p in target_dir.glob("*-healing.json")
        if p.name != "latest-healing.json" and p.is_file()
    ]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)

    reports: list[dict[str, Any]] = []
    for path in files[: max(0, limit)]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        reports.append(
            {
                "path": str(path),
                "model_id": data.get("model_id", ""),
                "generated_at": data.get("generated_at", ""),
                "proposal_count": data.get("proposal_count", len(data.get("proposals") or [])),
                "verified_pass": data.get("verified_pass"),
                "healed_model_path": data.get("healed_model_path", ""),
            }
        )
    return reports
