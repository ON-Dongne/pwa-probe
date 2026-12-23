"""
Natural-language Pure-AXTree QA Agent (`nl_agent.py`).

Design principles:
  1. CSS selector 0%: all element resolution, clicks, and verification run solely
     through `PureAXEngine` and pure CDP (`DOM.getNodeForLocation`,
     `Page.getLayoutMetrics`, `DOM.getContentQuads`).
  2. 100% deterministic offline operation with zero API key required.
     Optional LLM step planner activates ONLY when both `OND_PROBE_LLM_API_KEY`
     and `OND_PROBE_LLM_BASE_URL` environment variables are set (4s timeout via
     stdlib `urllib.request`, silent fallback to deterministic planner on any error).
  3. Human-in-the-loop intervention queue (`InterventionQueue` / `GLOBAL_INTERVENTION_QUEUE`)
     allows manual normalized taps `(nx, ny)` or direct AX queries during live runs.
  4. Recorded trajectories export directly to declarative XState-style MBT JSON models
     verified by `lint_model` and redacted via `_redact_obj`.
"""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import asdict, dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import threading
import time
from typing import Any
import urllib.error
import urllib.request

from .ax_engine import KNOWN_AX_ROLES, AXNodeInfo, PureAXEngine, canon_role
from .config import _redact_obj, redact_sensitive
from .mbt_runner import lint_model
from .session import ActiveSession

INTERACTIVE_ROLES: frozenset[str] = frozenset(
    {"button", "link", "tab", "radio", "switch", "checkbox", "textbox", "combobox"}
)
LANDMARK_ROLES: tuple[str, ...] = ("dialog", "navigation", "group", "region")
_ALLOWED_ACTION_KEYS: frozenset[str] = frozenset(
    {"type", "role", "name", "name_contains", "name_regex", "within", "states", "wait_ms"}
)
_MIDDLE_DOT_RE = re.compile(r"[\u00b7\u318d]")
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_ROUTE_RE = re.compile(r"/alerts/\d+(?:/(?:searching|report))?")

# Split Korean instructions on common sequential connectors without breaking
# standalone direction nouns such as "뒤" in "3D 뒤 방향".
_CONNECTOR_SPLIT_RE = re.compile(
    r"(?:\s*(?:,|->|=>|\u2192|그리고|그다음|다음으로|이후에|이후|확인한\s*뒤에?|이동한\s*뒤에?|완료한\s*뒤에?|선택한\s*뒤에?|누른\s*뒤에?|클릭한\s*뒤에?|탭한\s*뒤에?|연\s*뒤에?|닫은\s*뒤에?|저장한\s*뒤에?|마친\s*뒤에?|"
    r"[가-힣A-Za-z0-9]+(?:한|은|된)\s*뒤에?|다음에?|열고|누르고|눌러서?|클릭하고|클릭해|탭하고|탭해|"
    r"선택하고|체크하고|확인하고|이동하고|시작하고|저장하고|닫고|돌아가고|완료하고|마치고)\s*)"
)


def _strip_middle_dots(text: str) -> str:
    return _MIDDLE_DOT_RE.sub(" ", text)


def _sanitize_slug(raw: str, *, fallback: str = "item") -> str:
    cleaned = _SLUG_RE.sub("-", raw.lower()).strip("-")
    return cleaned or fallback


def _sanitize_ident(raw: str, *, fallback: str = "state") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", raw).strip("_").lower()
    if not cleaned:
        return fallback
    if cleaned[0].isdigit():
        return f"s_{cleaned}"
    return cleaned


def _norm_route(raw_url: str, base_url: str = "") -> str:
    path = raw_url
    if base_url and path.startswith(base_url):
        path = path[len(base_url):]
    path = re.sub(r"^https?://[^/]+", "", path)
    path = path.split("?", 1)[0].split("#", 1)[0].strip()
    if not path:
        return "/"
    if not path.startswith("/"):
        path = f"/{path}"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    return path


def _current_route(session: ActiveSession) -> str:
    try:
        return _norm_route(str(session.page.url), session.base_url)
    except Exception:  # noqa: BLE001
        return "/"


def _redact_clean(value: Any) -> Any:
    # AX labels are matched verbatim, including middle dots.
    return _redact_obj(value)


def _ax_node_within(node: AXNodeInfo) -> dict[str, str] | None:
    for ar, an in node.ancestors:
        if ar in LANDMARK_ROLES and an:
            return {"role": canon_role(ar), "name": an}
    return None


def _build_action_from_node(node: AXNodeInfo) -> dict[str, Any]:
    action: dict[str, Any] = {
        "type": "ax_click",
        "role": canon_role(node.role),
        "name": node.name,
    }
    within = _ax_node_within(node)
    if within:
        action["within"] = within
    return action


def _has_open_dialog(ax_nodes: list[dict[str, Any]]) -> str | None:
    for n in ax_nodes:
        if canon_role(n.get("role")) == "dialog":
            nm = str(n.get("name") or "").strip()
            return nm or "dialog"
    return None


def _find_text_node(
    ax_nodes: list[dict[str, Any]],
    needle: str,
    *,
    prefer_dialog: bool = False,
) -> dict[str, Any] | None:
    needle_norm = _strip_middle_dots(needle).strip()
    if not needle_norm:
        return None
    best: dict[str, Any] | None = None
    best_score = -1
    for n in ax_nodes:
        role = canon_role(n.get("role"))
        if role not in KNOWN_AX_ROLES:
            continue
        name = str(n.get("name") or "")
        if needle_norm not in _strip_middle_dots(name):
            continue
        score = 0
        if role == "statictext":
            score += 3
        elif role == "heading":
            score += 2
        elif role == "dialog":
            score += 1
        within = n.get("within")
        if prefer_dialog and isinstance(within, dict) and canon_role(within.get("role")) == "dialog":
            score += 5
        if score > best_score:
            best_score = score
            best = n
    return best


def _sanitize_ax_query(raw: dict[str, Any]) -> dict[str, Any] | None:
    role = canon_role(raw.get("role"))
    if not role or role not in KNOWN_AX_ROLES:
        return None
    out: dict[str, Any] = {"role": role}
    if raw.get("name") is not None and str(raw.get("name")).strip():
        out["name"] = str(raw["name"]).strip()
    elif raw.get("name_contains") is not None and str(raw.get("name_contains")).strip():
        out["name_contains"] = str(raw["name_contains"]).strip()
    elif raw.get("name_regex") is not None and str(raw.get("name_regex")).strip():
        out["name_regex"] = str(raw["name_regex"]).strip()
    else:
        return None

    within = raw.get("within")
    if isinstance(within, dict):
        w_role = canon_role(within.get("role"))
        if w_role and w_role in KNOWN_AX_ROLES:
            w_out: dict[str, Any] = {"role": w_role}
            if within.get("name") is not None and str(within.get("name")).strip():
                w_out["name"] = str(within["name"]).strip()
            elif within.get("name_contains") is not None and str(within.get("name_contains")).strip():
                w_out["name_contains"] = str(within["name_contains"]).strip()
            out["within"] = w_out

    states = raw.get("states")
    if isinstance(states, dict) and states:
        out["states"] = dict(states)

    size = raw.get("size")
    if (
        role in INTERACTIVE_ROLES
        and isinstance(size, list)
        and len(size) == 2
        and float(size[0]) >= 43.5
        and float(size[1]) >= 43.5
    ):
        out["min_size"] = [44, 44]
    return out


# ---------------------------------------------------------------------------
# 1. Trajectory Record
# ---------------------------------------------------------------------------
@dataclass
class AgentStepRecord:
    step_index: int
    actor: str  # "agent" | "human"
    from_route: str
    to_route: str
    from_state_id: str
    to_state_id: str
    event_name: str
    action: dict[str, Any]
    reason: str
    post_ax_nodes: list[dict[str, Any]]
    verified_hints: list[dict[str, Any]] = field(default_factory=list)

    def to_safe_dict(self) -> dict[str, Any]:
        return _redact_clean(asdict(self))


# ---------------------------------------------------------------------------
# 2. Human-in-the-Loop Intervention Queue
# ---------------------------------------------------------------------------
class InterventionQueue:
    """Thread-safe queue for live human taps, AX clicks, and finish requests."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: deque[dict[str, Any]] = deque()
        self._finish_requested = False

    def enqueue_tap(self, nx: float, ny: float, *, note: str = "") -> None:
        item = {
            "kind": "tap",
            "nx": max(0.0, min(1.0, float(nx))),
            "ny": max(0.0, min(1.0, float(ny))),
            "note": _strip_middle_dots(redact_sensitive(note)),
            "ts": round(time.time(), 3),
        }
        with self._lock:
            self._items.append(item)

    def enqueue_ax_click(self, query: dict[str, Any], *, note: str = "") -> None:
        item = {
            "kind": "ax_click",
            "query": _redact_clean(dict(query)),
            "note": _strip_middle_dots(redact_sensitive(note)),
            "ts": round(time.time(), 3),
        }
        with self._lock:
            self._items.append(item)

    def request_finish(self) -> None:
        with self._lock:
            self._finish_requested = True

    def pop_next(self) -> dict[str, Any] | None:
        with self._lock:
            if not self._items:
                return None
            return self._items.popleft()

    def should_finish(self) -> bool:
        with self._lock:
            return self._finish_requested

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._finish_requested = False

    def pending_count(self) -> int:
        with self._lock:
            return len(self._items)


GLOBAL_INTERVENTION_QUEUE = InterventionQueue()


# ---------------------------------------------------------------------------
# 3. Pure-CDP Point -> AX Query Resolver
# ---------------------------------------------------------------------------
async def _get_viewport_size(session: ActiveSession) -> tuple[float, float]:
    try:
        metrics = await session.cdp.send("Page.getLayoutMetrics")
        vv = metrics.get("cssVisualViewport") or {}
        vw = float(vv.get("clientWidth") or 0.0)
        vh = float(vv.get("clientHeight") or 0.0)
        if vw > 0 and vh > 0:
            return vw, vh
    except Exception:  # noqa: BLE001
        pass
    try:
        vp = await session.page.evaluate(
            "() => ({ w: window.innerWidth || 0, h: window.innerHeight || 0 })"
        )
        vw = float((vp or {}).get("w") or 0.0)
        vh = float((vp or {}).get("h") or 0.0)
        if vw > 0 and vh > 0:
            return vw, vh
    except Exception:  # noqa: BLE001
        pass
    return 360.0, 800.0


async def _find_interactive_via_dom_hit(
    session: ActiveSession,
    ax: PureAXEngine,
    x: int,
    y: int,
    interactive_by_bid: dict[int, list[AXNodeInfo]],
) -> AXNodeInfo | None:
    try:
        await session.cdp.send("DOM.enable")
        hit = await session.cdp.send(
            "DOM.getNodeForLocation",
            {"x": x, "y": y, "includeUserAgentShadowDOM": False},
        )
        hit_bid = hit.get("backendNodeId")
        if hit_bid is None:
            return None
        hit_bid_int = int(hit_bid)
        if hit_bid_int in interactive_by_bid:
            return interactive_by_bid[hit_bid_int][0]

        # Walk ancestor DOM elements via pure CDP without any CSS selector.
        resolved = await session.cdp.send("DOM.resolveNode", {"backendNodeId": hit_bid_int})
        cur_oid = (resolved.get("object") or {}).get("objectId")
        for _ in range(8):
            if not cur_oid:
                break
            step = await session.cdp.send(
                "Runtime.callFunctionOn",
                {
                    "objectId": cur_oid,
                    "functionDeclaration": "function() { return this && this.parentElement ? this.parentElement : null; }",
                },
            )
            next_oid = (step.get("result") or {}).get("objectId")
            if not next_oid:
                break
            desc = await session.cdp.send("DOM.describeNode", {"objectId": next_oid})
            anc_bid = (desc.get("node") or {}).get("backendNodeId")
            if anc_bid is not None and int(anc_bid) in interactive_by_bid:
                return interactive_by_bid[int(anc_bid)][0]
            cur_oid = next_oid
    except Exception:  # noqa: BLE001
        return None
    return None


async def resolve_point_to_ax_query(
    session: ActiveSession,
    nx: float,
    ny: float,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """
    Convert normalized `(nx, ny)` in `[0, 1]` into a Pure-AXTree click query
    using `Page.getLayoutMetrics`, `DOM.getNodeForLocation`, and
    `DOM.getContentQuads` box fallback (CSS selector 0%).
    """
    nx_c = max(0.0, min(1.0, float(nx)))
    ny_c = max(0.0, min(1.0, float(ny)))
    vw, vh = await _get_viewport_size(session)
    x = int(round(nx_c * vw))
    y = int(round(ny_c * vh))
    x = max(0, min(max(0, int(round(vw)) - 1), x))
    y = max(0, min(max(0, int(round(vh)) - 1), y))

    ax = PureAXEngine(session.cdp)
    nodes = await ax.snapshot()
    interactive_nodes = [
        n for n in nodes if n.role in INTERACTIVE_ROLES and n.states.get("disabled") is not True
    ]
    interactive_by_bid: dict[int, list[AXNodeInfo]] = {}
    for n in interactive_nodes:
        if n.backend_dom_node_id is not None:
            interactive_by_bid.setdefault(n.backend_dom_node_id, []).append(n)

    chosen = await _find_interactive_via_dom_hit(session, ax, x, y, interactive_by_bid)
    chosen_box = await ax.get_box(chosen) if chosen is not None else None

    if chosen is None:
        best_area = float("inf")
        for n in interactive_nodes:
            box = await ax.get_box(n)
            if not box or box.width <= 0 or box.height <= 0:
                continue
            if box.left <= x <= box.right and box.top <= y <= box.bottom:
                area = box.width * box.height
                if area < best_area:
                    best_area = area
                    chosen = n
                    chosen_box = box

    if chosen is None:
        return None, None

    action_dict = _build_action_from_node(chosen)
    box_meta = (
        {
            "left": chosen_box.left,
            "top": chosen_box.top,
            "width": chosen_box.width,
            "height": chosen_box.height,
        }
        if chosen_box
        else None
    )
    hit_meta = {
        "x": x,
        "y": y,
        "vw": round(vw, 1),
        "vh": round(vh, 1),
        "role": canon_role(chosen.role),
        "name": chosen.name,
        "box": box_meta,
    }
    return _redact_clean(action_dict), _redact_clean(hit_meta)


# ---------------------------------------------------------------------------
# 4. Deterministic Korean Goal Parser
# ---------------------------------------------------------------------------
def _make_milestone(
    *,
    kind: str,
    intent: str,
    raw: str,
    target_role: str | None = None,
    keywords: list[str] | None = None,
    verify_contains: str | None = None,
    within_dialog: bool = False,
    expect_dialog: str | None = None,
) -> dict[str, Any]:
    ms: dict[str, Any] = {
        "kind": kind,
        "intent": intent,
        "raw": _strip_middle_dots(raw.strip()),
        "target_role": target_role,
        "keywords": [_strip_middle_dots(k) for k in (keywords or []) if k],
        "verify_contains": _strip_middle_dots(verify_contains) if verify_contains else None,
    }
    if within_dialog:
        ms["within_dialog"] = True
    if expect_dialog:
        ms["expect_dialog"] = _strip_middle_dots(expect_dialog)
    return ms


def _split_korean_clauses(goal: str) -> list[str]:
    text = _strip_middle_dots(goal).strip()
    if not text:
        return []
    # Protect compound button label "마치고 저장하기" so connector splitting keeps it intact.
    placeholder = "__FINISH_SAVE__"
    protected = re.sub(r"마치고\s*저장(?:하기|해줘|하고)?", placeholder, text)

    parts: list[str] = []
    pos = 0
    for m in _CONNECTOR_SPLIT_RE.finditer(protected):
        end = m.end()
        seg = protected[pos:end].strip()
        if seg:
            parts.append(seg)
        pos = end
    tail = protected[pos:].strip()
    if tail:
        parts.append(tail)

    restored = [p.replace(placeholder, "마치고 저장하기").strip() for p in parts]
    return [c for c in restored if c]


def _extract_generic_keywords(clause: str) -> list[str]:
    quoted = re.findall(r"['\"]([^'\"]+)['\"]", clause)
    if quoted:
        return [q.strip() for q in quoted if q.strip()]
    stop = {
        "비로그인", "로그인", "상태", "상태에서", "상세", "화면", "화면에서", "페이지", "페이지에서",
        "열고", "누르고", "눌러", "눌러서", "눌러줘", "클릭하고", "클릭해", "클릭", "탭하고", "탭해",
        "선택하고", "체크하고", "확인하고", "확인한", "확인해", "확인", "이동하고", "이동한", "이동해",
        "뒤", "뒤에", "다음", "다음에", "그리고", "문구", "문구를", "버튼", "버튼을", "링크", "탭을",
        "메뉴", "닫아줘", "닫고", "닫기", "해줘", "주세요", "보여줘", "완료",
    }
    cleaned = re.sub(r"[^\w가-힣\s/]", " ", clause)
    tokens: list[str] = []
    for tok in cleaned.split():
        t = re.sub(r"(?:에서|으로|에게|까지|부터|를|을|로|의|는|은|가|이)$", "", tok).strip()
        if len(t) >= 2 and t not in stop and t not in tokens:
            tokens.append(t)
    return tokens[:6]


def _parse_clause_to_milestones(clause: str, *, context_dialog_112: bool) -> list[dict[str, Any]]:
    c = clause.strip()
    if not c:
        return []
    out: list[dict[str, Any]] = []

    # 112 safety notice open
    if "112" in c and any(k in c for k in ("안전 안내", "안전", "신고", "시트", "열고", "열어")):
        if not any(k in c for k in ("시연용", "차단")):
            out.append(
                _make_milestone(
                    kind="action",
                    intent="open_112_safety",
                    raw=c,
                    target_role="button",
                    keywords=["112 신고", "112", "신고"],
                    expect_dialog="112 신고 안전 안내",
                )
            )
            return out

    # Demo 112 block button + verification sentence inside dialog
    if ("시연용" in c and "차단" in c) or ("112" in c and "차단" in c):
        out.append(
            _make_milestone(
                kind="action",
                intent="trigger_112_demo_block",
                raw=c,
                target_role="button",
                keywords=["112에 전화하기 (시연용 차단)", "시연용 차단", "112에 전화하기", "시연용"],
                verify_contains="시연용 TEST 경보라",
                within_dialog=True,
            )
        )
        out.append(
            _make_milestone(
                kind="verify",
                intent="verify_112_demo_blocked",
                raw=c,
                target_role="statictext",
                keywords=["시연용 TEST 경보라", "실제 112 전화를 연결하지 않습니다"],
                verify_contains="시연용 TEST 경보라",
                within_dialog=True,
            )
        )
        return out

    # Close dialog / modal
    if any(k in c for k in ("닫아", "닫고", "닫기", "닫은")):
        out.append(
            _make_milestone(
                kind="action",
                intent="close_dialog",
                raw=c,
                target_role="button",
                keywords=["닫기"],
                within_dialog=True,
            )
        )
        return out

    # Sighting report flows
    if "비슷한 사람" in c or ("목격" in c and "제보" in c) or ("제보하기" in c):
        out.append(
            _make_milestone(
                kind="action",
                intent="open_sighting_report",
                raw=c,
                target_role="button",
                keywords=["비슷한 사람 제보하기", "비슷한 사람", "제보하기"],
            )
        )
        return out

    if "옷차림" in c:
        out.append(
            _make_milestone(
                kind="action",
                intent="select_outfit_similar",
                raw=c,
                target_role="checkbox",
                keywords=["옷차림이 비슷해요", "옷차림"],
            )
        )
        return out

    if "제보 보내" in c or "제보 제출" in c:
        out.append(
            _make_milestone(
                kind="action",
                intent="submit_sighting_report",
                raw=c,
                target_role="button",
                keywords=["제보 보내기", "제보 보내"],
            )
        )
        return out

    if "경보로 돌아가" in c:
        out.append(
            _make_milestone(
                kind="action",
                intent="return_to_alert",
                raw=c,
                target_role="button",
                keywords=["경보로 돌아가기", "돌아가기"],
            )
        )
        return out

    # Search lifecycle
    if "마치고 저장" in c or ("저장" in c and "마치" in c):
        out.append(
            _make_milestone(
                kind="action",
                intent="confirm_finish_search",
                raw=c,
                target_role="button",
                keywords=["마치고 저장하기", "마치고 저장", "저장하기"],
                within_dialog=True,
            )
        )
        return out

    if "수색 마치" in c or "수색 종료" in c:
        out.append(
            _make_milestone(
                kind="action",
                intent="open_finish_search",
                raw=c,
                target_role="button",
                keywords=["수색 마치기", "수색 마치"],
                expect_dialog="수색 마치기 확인",
            )
        )
        return out

    if "수색 참여" in c or "수색 이어" in c or "수색 시작" in c:
        out.append(
            _make_milestone(
                kind="action",
                intent="start_search",
                raw=c,
                target_role="button",
                keywords=["수색 참여하기", "수색 이어하기", "수색 참여", "수색 이어"],
            )
        )
        return out

    # Login / Logout flows
    if "시민 1" in c or "시민1" in c:
        out.append(
            _make_milestone(
                kind="action",
                intent="demo_login_citizen_1",
                raw=c,
                target_role="button",
                keywords=["시민 1로 시작하기", "시민 1"],
                within_dialog=True,
            )
        )
        return out

    if "시민 2" in c or "시민2" in c:
        out.append(
            _make_milestone(
                kind="action",
                intent="demo_login_citizen_2",
                raw=c,
                target_role="button",
                keywords=["시민 2로 시작하기", "시민 2"],
                within_dialog=True,
            )
        )
        return out

    if "로그인하기" in c or ("로그인" in c and any(k in c for k in ("열고", "눌러", "누르고", "클릭", "시트", "시작"))):
        if "비로그인" not in c:
            out.append(
                _make_milestone(
                    kind="action",
                    intent="open_login_sheet",
                    raw=c,
                    target_role="button",
                    keywords=["로그인하기", "로그인"],
                    expect_dialog="참여 로그인 안내",
                )
            )
            return out

    if "로그아웃" in c and any(k in c for k in ("눌러", "누르고", "클릭", "해줘")):
        out.append(
            _make_milestone(
                kind="action",
                intent="logout",
                raw=c,
                target_role="button",
                keywords=["로그아웃"],
            )
        )
        return out

    # 3D mannequin rotation buttons (may list multiple directions in one clause)
    if "3D" in c.upper() or "방향" in c or any(re.search(rf"(?:^|\s){d}(?:\s|$|면|모습|으로|쪽)", c) for d in ("앞", "옆", "뒤")):
        found_dirs: list[tuple[int, str, list[str]]] = []
        for d, kws in (
            ("앞", ["앞", "정면"]),
            ("옆", ["옆", "측면"]),
            ("뒤", ["뒤", "뒷모습"]),
        ):
            m = re.search(rf"(?:^|\s)({d})(?:\s|$|면|모습|으로|쪽)", c)
            if m and not (d == "뒤" and ("뒤에" in c or "한 뒤" in c or "뒤로" in c)):
                found_dirs.append((m.start(), d, kws))
        found_dirs.sort(key=lambda item: item[0])
        if found_dirs:
            for _, d, kws in found_dirs:
                out.append(
                    _make_milestone(
                        kind="action",
                        intent=f"rotate_3d_{_sanitize_ident(d, fallback='view')}",
                        raw=c,
                        target_role="button",
                        keywords=kws,
                    )
                )
            return out

    # Admin flows
    if "해제 이력" in c:
        out.append(
            _make_milestone(
                kind="action",
                intent="open_admin_release_history",
                raw=c,
                target_role="tab",
                keywords=["해제 이력"],
            )
        )
        return out

    if "관제" in c and any(k in c for k in ("이동", "열고", "눌러", "탭")):
        out.append(
            _make_milestone(
                kind="action",
                intent="open_admin",
                raw=c,
                target_role="link",
                keywords=["관제"],
            )
        )
        return out

    # Bottom navigation tabs
    if "수색 현황" in c and any(k in c for k in ("탭", "이동", "눌러", "누르고", "클릭", "열고")):
        out.append(
            _make_milestone(
                kind="action",
                intent="nav_status_tab",
                raw=c,
                target_role="link",
                keywords=["수색 현황"],
            )
        )
        return out

    if "마이" in c and any(k in c for k in ("탭", "이동", "눌러", "누르고", "클릭", "열고")):
        out.append(
            _make_milestone(
                kind="action",
                intent="nav_my_tab",
                raw=c,
                target_role="link",
                keywords=["마이"],
            )
        )
        return out

    if "홈" in c and any(k in c for k in ("탭", "이동", "돌아가", "눌러", "누르고", "클릭")):
        out.append(
            _make_milestone(
                kind="action",
                intent="nav_home_tab",
                raw=c,
                target_role="link",
                keywords=["홈"],
            )
        )
        return out

    if "돌아가" in c or "뒤로" in c:
        out.append(
            _make_milestone(
                kind="action",
                intent="go_back",
                raw=c,
                target_role="link",
                keywords=["뒤로", "돌아가기", "경보로 돌아가기"],
            )
        )
        return out

    # Generic verify clause
    if "확인" in c or "문구" in c or "노출" in c:
        kws = _extract_generic_keywords(c)
        if kws:
            out.append(
                _make_milestone(
                    kind="verify",
                    intent="verify_text",
                    raw=c,
                    target_role="statictext",
                    keywords=kws,
                    verify_contains=kws[0],
                    within_dialog=context_dialog_112,
                )
            )
            return out

    # Generic action fallback
    kws = _extract_generic_keywords(c)
    if kws:
        out.append(
            _make_milestone(
                kind="action",
                intent="generic_action",
                raw=c,
                target_role="button",
                keywords=kws,
                within_dialog=context_dialog_112,
            )
        )
    return out


def parse_korean_goal(goal: str) -> dict[str, Any]:
    """
    Parse a Korean/English natural-language QA goal into initial route,
    auth reset preference, and ordered action/verify milestones.
    """
    safe_goal = _strip_middle_dots(goal or "").strip()
    lower = safe_goal.lower()

    m_route = _ROUTE_RE.search(safe_goal)
    if m_route:
        initial_path = m_route.group(0)
    elif "상세" in safe_goal or "112" in lower:
        initial_path = "/alerts/1"
    elif "수색 현황" in safe_goal or "/status" in lower:
        initial_path = "/status"
    elif "마이" in safe_goal or "/my" in lower:
        initial_path = "/my"
    elif "관제" in safe_goal or "/admin" in lower:
        initial_path = "/admin"
    else:
        initial_path = "/"

    if any(k in lower for k in ("비로그인", "로그아웃", "게스트", "guest", "unauth", "logged out")):
        clear_auth = True
    elif any(k in lower for k in ("로그인 상태", "로그인된", "로그인한 상태", "logged in", "authenticated")):
        clear_auth = False
    else:
        clear_auth = True

    clauses = _split_korean_clauses(safe_goal)
    milestones: list[dict[str, Any]] = []
    in_112_dialog = False
    for clause in clauses:
        parsed = _parse_clause_to_milestones(clause, context_dialog_112=in_112_dialog)
        for ms in parsed:
            milestones.append(ms)
            if ms["intent"] == "open_112_safety":
                in_112_dialog = True
            elif ms["intent"] == "close_dialog":
                in_112_dialog = False

    # If the user asked for the whole 112 safety notice flow in one sentence without
    # a connector split between open and block, avoid empty milestones.
    if not milestones and safe_goal:
        kws = _extract_generic_keywords(safe_goal)
        milestones.append(
            _make_milestone(
                kind="action",
                intent="generic_action",
                raw=safe_goal,
                target_role="button",
                keywords=kws or [safe_goal[:20]],
            )
        )

    return {
        "initial_path": initial_path,
        "clear_auth": clear_auth,
        "milestones": milestones,
    }


# ---------------------------------------------------------------------------
# 5. Trajectory -> Declarative MBT JSON Model Exporter
# ---------------------------------------------------------------------------
def _pick_required_ax_anchors(
    ax_nodes: list[dict[str, Any]],
    *,
    verified_hints: list[dict[str, Any]] | None = None,
    outgoing_action: dict[str, Any] | None = None,
    max_anchors: int = 3,
) -> list[dict[str, Any]]:
    anchors: list[dict[str, Any]] = []
    seen: set[str] = set()

    def _add(raw_q: dict[str, Any] | None) -> None:
        if not raw_q or len(anchors) >= max_anchors:
            return
        q = _sanitize_ax_query(raw_q)
        if not q:
            return
        key = json.dumps(q, sort_keys=True, ensure_ascii=False)
        if key in seen:
            return
        seen.add(key)
        anchors.append(q)

    # 1) Observed dialog landmark first
    for n in ax_nodes:
        if canon_role(n.get("role")) == "dialog" and str(n.get("name") or "").strip():
            _add(n)
            break

    # 2) Verified hints discovered during this state (e.g. demo block notice text)
    for hint in verified_hints or []:
        _add(hint)

    # 3) Observed heading
    for n in ax_nodes:
        if canon_role(n.get("role")) == "heading" and str(n.get("name") or "").strip():
            _add(n)
            break

    # 4) Outgoing action control from this state
    if outgoing_action and outgoing_action.get("type", "ax_click") == "ax_click":
        act_copy = dict(outgoing_action)
        # Try enriching with observed size from ax_nodes for min_size when >= 44px
        for n in ax_nodes:
            if (
                canon_role(n.get("role")) == canon_role(act_copy.get("role"))
                and str(n.get("name") or "").strip() == str(act_copy.get("name") or "").strip()
            ):
                if n.get("size"):
                    act_copy["size"] = n["size"]
                break
        _add(act_copy)

    # 5) Fallback primary interactive controls
    for n in ax_nodes:
        if len(anchors) >= max_anchors:
            break
        if canon_role(n.get("role")) in ("button", "link", "tab") and str(n.get("name") or "").strip():
            _add(n)

    return anchors


def _sanitize_model_action(action: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(action, dict):
        return None
    atype = str(action.get("type") or "ax_click").strip()
    if atype != "ax_click":
        return None
    role = canon_role(action.get("role"))
    if not role or role not in KNOWN_AX_ROLES:
        return None
    clean: dict[str, Any] = {"type": "ax_click"}
    for k, v in action.items():
        if k not in _ALLOWED_ACTION_KEYS or v is None:
            continue
        if k == "role":
            clean["role"] = role
        elif k == "within" and isinstance(v, dict):
            w_role = canon_role(v.get("role"))
            if w_role and w_role in KNOWN_AX_ROLES:
                w_clean: dict[str, Any] = {"role": w_role}
                if v.get("name") is not None and str(v.get("name")).strip():
                    w_clean["name"] = str(v["name"]).strip()
                elif v.get("name_contains") is not None and str(v.get("name_contains")).strip():
                    w_clean["name_contains"] = str(v["name_contains"]).strip()
                clean["within"] = w_clean
        elif k == "name" and str(v).strip():
            clean["name"] = str(v).strip()
        elif k == "name_contains" and str(v).strip():
            clean["name_contains"] = str(v).strip()
        elif k == "name_regex" and str(v).strip():
            clean["name_regex"] = str(v).strip()
        elif k == "wait_ms":
            clean["wait_ms"] = max(0, int(v))
        elif k == "states" and isinstance(v, dict):
            clean["states"] = dict(v)
    if not any(k in clean for k in ("name", "name_contains", "name_regex")):
        return None
    return clean


def export_trajectory_to_model(
    goal: str,
    initial_path: str,
    clear_auth: bool,
    initial_ax_nodes: list[dict[str, Any]],
    steps: list[AgentStepRecord],
    *,
    model_id: str | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    """
    Export a recorded trajectory into a declarative MBT JSON state machine
    that passes `lint_model(model) == []` and redacts all sensitive values.
    """
    norm_init_path = _norm_route(initial_path)
    safe_goal = _strip_middle_dots(redact_sensitive(goal)).strip()
    digest = hashlib.sha1(f"{safe_goal}:{norm_init_path}".encode("utf-8")).hexdigest()[:8]
    safe_model_id = _sanitize_slug(model_id, fallback=f"nl-agent-{digest}") if model_id else f"nl-agent-{digest}"
    safe_title = _strip_middle_dots(redact_sensitive(title or f"NL Agent: {safe_goal}")).strip()

    states: dict[str, dict[str, Any]] = {}
    state_nodes: dict[str, list[dict[str, Any]]] = {}
    state_routes: dict[str, str] = {}
    state_hints: dict[str, list[dict[str, Any]]] = {}
    state_desc: dict[str, str] = {}
    state_outgoing_action: dict[str, dict[str, Any]] = {}

    initial_state_id = _sanitize_ident(steps[0].from_state_id, fallback="s0_initial") if steps else "s0_initial"
    state_nodes[initial_state_id] = list(initial_ax_nodes)
    state_routes[initial_state_id] = norm_init_path
    state_desc[initial_state_id] = f"Initial state ({norm_init_path})"

    for st in steps:
        src = _sanitize_ident(st.from_state_id, fallback=f"s{st.step_index}_from")
        dst = _sanitize_ident(st.to_state_id, fallback=f"s{st.step_index + 1}_to")
        if src not in state_routes:
            state_routes[src] = _norm_route(st.from_route)
            state_nodes[src] = []
            state_desc[src] = f"State {src} ({state_routes[src]})"

        clean_act = _sanitize_model_action(st.action)
        if clean_act is not None and src not in state_outgoing_action:
            state_outgoing_action[src] = clean_act

        state_routes[dst] = _norm_route(st.to_route)
        state_nodes[dst] = list(st.post_ax_nodes)
        if st.verified_hints:
            state_hints.setdefault(dst, []).extend(list(st.verified_hints))
        actor_label = "human" if st.actor == "human" else "agent"
        state_desc[dst] = f"After {actor_label} action {st.event_name} ({state_routes[dst]})"

    for s_id in state_routes:
        route = state_routes[s_id]
        anchors = _pick_required_ax_anchors(
            state_nodes.get(s_id, []),
            verified_hints=state_hints.get(s_id),
            outgoing_action=state_outgoing_action.get(s_id),
            max_anchors=3,
        )
        states[s_id] = {
            "description": _strip_middle_dots(state_desc.get(s_id, f"State {s_id} ({route})")),
            "url_regex": f"^{re.escape(route)}$",
            "spec_ref": f"NL Agent ({safe_model_id})",
            "required_ax": anchors,
            "on": {},
        }

    for st in steps:
        src = _sanitize_ident(st.from_state_id, fallback=f"s{st.step_index}_from")
        dst = _sanitize_ident(st.to_state_id, fallback=f"s{st.step_index + 1}_to")
        clean_act = _sanitize_model_action(st.action)
        if clean_act is None or src not in states or dst not in states:
            continue
        base_ev = re.sub(r"[^A-Za-z0-9_]+", "_", st.event_name or f"STEP_{st.step_index}").strip("_").upper()
        if not base_ev:
            base_ev = f"STEP_{st.step_index}"
        ev_name = base_ev
        on_map: dict[str, Any] = states[src]["on"]
        suffix = 2
        while ev_name in on_map:
            ev_name = f"{base_ev}_{suffix}"
            suffix += 1
        actor_tag = "human" if st.actor == "human" else "agent"
        on_map[ev_name] = {
            "spec_ref": _strip_middle_dots(redact_sensitive(f"{actor_tag}: {st.reason}")),
            "action": clean_act,
            "target": dst,
        }

    # Drop empty `on` maps for terminal states to match existing MBT model style
    for s_def in states.values():
        if not s_def["on"]:
            s_def.pop("on", None)

    model: dict[str, Any] = {
        "id": safe_model_id,
        "title": safe_title,
        "initial": initial_state_id,
        "setup": {
            "initial_path": norm_init_path,
            "clear_auth": bool(clear_auth),
            "geolocation_preset": "seed_yeoksam",
            "auto_allow_os_permission": True,
        },
        "states": states,
    }
    model = _redact_clean(model)

    # Final safety pass: ensure lint_model(model) == []
    if lint_model(model):
        for s_def in (model.get("states") or {}).values():
            s_def["required_ax"] = [
                q for q in (s_def.get("required_ax") or []) if canon_role(q.get("role")) in KNOWN_AX_ROLES
            ]
            on_map = s_def.get("on")
            if isinstance(on_map, dict):
                bad_evs = [
                    ev
                    for ev, tr in on_map.items()
                    if canon_role(((tr.get("action") or {}).get("role"))) not in KNOWN_AX_ROLES
                ]
                for ev in bad_evs:
                    on_map.pop(ev, None)
                if not on_map:
                    s_def.pop("on", None)

    return model


# ---------------------------------------------------------------------------
# 6. Optional LLM Planner (only when both env vars are set)
# ---------------------------------------------------------------------------
def _llm_pick_candidate(
    *,
    goal: str,
    milestone: dict[str, Any],
    route: str,
    candidates: list[AXNodeInfo],
) -> tuple[AXNodeInfo, str] | None:
    api_key = os.environ.get("OND_PROBE_LLM_API_KEY", "").strip()
    base_url = os.environ.get("OND_PROBE_LLM_BASE_URL", "").strip()
    if not api_key or not base_url or not candidates:
        return None

    endpoint = base_url.rstrip("/")
    if not endpoint.endswith("/chat/completions"):
        endpoint = f"{endpoint}/chat/completions"

    model_name = os.environ.get("OND_PROBE_LLM_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"
    compact = []
    for idx, node in enumerate(candidates[:30]):
        item: dict[str, Any] = {
            "index": idx,
            "role": canon_role(node.role),
            "name": _strip_middle_dots(redact_sensitive(node.name)),
        }
        within = _ax_node_within(node)
        if within:
            item["within"] = _redact_clean(within)
        compact.append(item)

    payload = {
        "model": model_name,
        "temperature": 0,
        "messages": [
            {
                "role": "system",
                "content": "Pick the single best AX node index to click for the current QA milestone. Reply ONLY JSON: {\"index\": int, \"reason\": str}.",
            },
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "goal": _strip_middle_dots(redact_sensitive(goal)),
                        "milestone": _redact_clean(milestone),
                        "route": redact_sensitive(_norm_route(route)),
                        "candidates": compact,
                    },
                    ensure_ascii=False,
                ),
            },
        ],
    }

    try:
        req = urllib.request.Request(
            endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=4.0) as resp:
            if resp.status != 200:
                return None
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
        content = str((((body.get("choices") or [{}])[0].get("message") or {}).get("content")) or "").strip()
        if content.startswith("```"):
            content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.S).strip()
        parsed = json.loads(content)
        idx = int(parsed["index"])
        if 0 <= idx < len(candidates[:30]):
            reason = _strip_middle_dots(redact_sensitive(str(parsed.get("reason") or "LLM planner selection")))
            return candidates[idx], reason
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError, OSError, TypeError):
        return None
    except Exception:  # noqa: BLE001
        return None
    return None


# ---------------------------------------------------------------------------
# 7. Natural Language Agent Runner
# ---------------------------------------------------------------------------
def _make_state_id(step_idx: int, route: str, ax_nodes: list[dict[str, Any]], label: str) -> str:
    route_part = "home" if route == "/" else _sanitize_ident(route.strip("/"), fallback="page")
    dialog_name = _has_open_dialog(ax_nodes)
    if dialog_name:
        return _sanitize_ident(f"s{step_idx}_{route_part}_dialog_{label}")[:48]
    return _sanitize_ident(f"s{step_idx}_{route_part}_{label}")[:48]


def _make_event_name(action: dict[str, Any], milestone: dict[str, Any] | None, *, actor: str) -> str:
    if milestone and milestone.get("intent") and actor == "agent":
        base = str(milestone["intent"])
    else:
        role = canon_role(action.get("role")) or "node"
        nm = str(action.get("name") or action.get("name_contains") or "")
        h = hashlib.sha1(f"{role}:{nm}".encode("utf-8")).hexdigest()[:4]
        base = f"{actor}_click_{role}_{h}"
    ev = re.sub(r"[^A-Za-z0-9_]+", "_", base).strip("_").upper()
    return ev or "AX_CLICK"


def _action_dedup_key(route: str, action: dict[str, Any]) -> tuple[str, str]:
    sig = json.dumps(
        {
            "role": canon_role(action.get("role")),
            "name": action.get("name"),
            "within": action.get("within"),
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return (_norm_route(route), sig)


def _allowed_target(node: AXNodeInfo, intent: str = "") -> bool:
    # The seed's demo button blocks dialing. A live alert can expose tel:112 instead.
    if intent == "trigger_112_demo_block":
        return (
            node.role == "button" and node.name == "112에 전화하기 (시연용 차단)"
            and ("dialog", "112 신고 안전 안내") in node.ancestors
        )
    if intent == "open_112_safety":
        return node.role == "button" and node.name == "112 신고"
    return not ("112" in node.name and ("전화" in node.name or node.role == "link")) or (
        node.role == "button" and node.name == "112에 전화하기 (시연용 차단)"
    )


def _score_candidate(
    node: AXNodeInfo,
    milestone: dict[str, Any],
    *,
    active_dialog: str | None,
) -> int:
    name = _strip_middle_dots(node.name or "").strip()
    if not name:
        return -1
    role = canon_role(node.role)
    intent = str(milestone.get("intent") or "")
    target_role = canon_role(milestone.get("target_role")) if milestone.get("target_role") else None
    keywords: list[str] = [str(k).strip() for k in (milestone.get("keywords") or []) if str(k).strip()]
    within = _ax_node_within(node)
    in_dialog = bool(within and within.get("role") == "dialog")

    score = 0
    if target_role and role == target_role:
        score += 12
    elif target_role == "tab" and role in ("button", "link"):
        score += 6
    elif target_role == "link" and role == "tab":
        score += 6

    matched_kw = False
    for idx, kw in enumerate(keywords):
        priority_bonus = max(0, 10 - idx * 2)
        if name == kw:
            score += 60 + priority_bonus
            matched_kw = True
        elif kw in name:
            score += 35 + priority_bonus
            matched_kw = True

    if not matched_kw:
        return -1

    prefer_dialog = bool(milestone.get("within_dialog")) or intent in (
        "close_dialog",
        "trigger_112_demo_block",
        "confirm_finish_search",
        "demo_login_citizen_1",
        "demo_login_citizen_2",
    )
    if active_dialog and prefer_dialog:
        score += 45 if in_dialog else -30
    elif active_dialog and in_dialog and intent != "open_112_safety":
        score += 10

    # Avoid clicking the "112 신고" background button when trying to trigger the demo block inside the dialog
    if intent == "trigger_112_demo_block" and "차단" in name:
        score += 40
    if intent == "open_112_safety" and "차단" in name:
        score -= 50

    return score


class NaturalLanguageAgentRunner:
    """Runs Korean/English NL goals via PureAXEngine with optional human intervention."""

    def __init__(
        self,
        session: ActiveSession,
        *,
        intervention_queue: InterventionQueue | None = None,
        recorder: Any | None = None,
    ) -> None:
        self.session = session
        self.ax = PureAXEngine(session.cdp)
        self.intervention_queue = intervention_queue or GLOBAL_INTERVENTION_QUEUE
        self.recorder = recorder

    async def _emit_log(self, tag: str, message: str, *, level: str = "info", detail: str = "") -> None:
        try:
            from .live_hub import LIVE_HUB

            if LIVE_HUB.enabled:
                LIVE_HUB.log(tag, redact_sensitive(message), level=level, detail=redact_sensitive(detail))
        except Exception:  # noqa: BLE001
            pass

    async def _emit_vitals(self, label: str) -> None:
        try:
            from .live_hub import LIVE_HUB
            from .vitals_sensor import sample_invisible_vitals

            if LIVE_HUB.enabled:
                await sample_invisible_vitals(self.session, label=_strip_middle_dots(label), emit_live=True)
        except Exception:  # noqa: BLE001
            pass

    async def _click_when_ready(self, action: dict[str, Any]) -> dict[str, Any]:
        # A splash or transition can cover a node already visible in the AX tree.
        # Only retry failures detected before dispatch, never a partially sent click.
        for attempt in range(11):
            try:
                return await self.ax.click(action)
            except RuntimeError as exc:
                if attempt == 10 or "가려져 있습니다" not in str(exc):
                    raise
                await self.session.page.wait_for_timeout(150)

    async def _notify_recorder(self, label: str, click: dict[str, Any] | None = None) -> None:
        if self.recorder is None:
            return
        try:
            tap = None
            if click and click.get("box"):
                box = click["box"]
                tap = {
                    "x": box["cx"], "y": box["cy"],
                    "role": click["role"], "name": click["name"],
                }
            await self.recorder.capture_step_frame(self.session, label, tap=tap)
        except Exception as exc:
            await self._emit_log("NL-AGENT", f"Replay capture failed: {exc}", level="warn")

    def _check_milestone_satisfied(
        self,
        milestone: dict[str, Any],
        ax_nodes: list[dict[str, Any]],
        *,
        action_done: bool,
        dialog_was_seen: bool,
    ) -> tuple[bool, dict[str, Any] | None]:
        kind = milestone.get("kind")
        intent = str(milestone.get("intent") or "")
        verify_contains = milestone.get("verify_contains")
        expect_dialog = milestone.get("expect_dialog")
        open_dialog = _has_open_dialog(ax_nodes)

        if kind == "verify":
            needle = str(verify_contains or (milestone.get("keywords") or [""])[0] or "").strip()
            hit = _find_text_node(ax_nodes, needle, prefer_dialog=bool(open_dialog))
            return (hit is not None), hit

        if expect_dialog:
            for n in ax_nodes:
                if canon_role(n.get("role")) == "dialog" and expect_dialog in str(n.get("name") or ""):
                    return True, {"role": "dialog", "name": str(n.get("name") or "")}
            return False, None

        if intent == "close_dialog":
            if action_done and not open_dialog:
                return True, None
            if dialog_was_seen and not open_dialog:
                return True, None
            return False, None

        if intent == "trigger_112_demo_block" and verify_contains:
            hit = _find_text_node(ax_nodes, str(verify_contains), prefer_dialog=True)
            if hit is not None:
                return True, hit
            return False, None

        return action_done, None

    async def _pick_next_action(
        self,
        *,
        goal: str,
        milestone: dict[str, Any],
        route: str,
        ax_nodes: list[dict[str, Any]],
        tried_keys: set[tuple[str, str]],
    ) -> tuple[dict[str, Any] | None, str]:
        raw_nodes = await self.ax.snapshot()
        candidates = [
            n
            for n in raw_nodes
            if n.role in INTERACTIVE_ROLES and n.states.get("disabled") is not True and (n.name or "").strip()
            and _allowed_target(n, milestone["intent"])
        ]
        # Filter out already-tried (route, action) pairs to avoid loops
        fresh_candidates = [
            n for n in candidates if _action_dedup_key(route, _build_action_from_node(n)) not in tried_keys
        ]
        if not fresh_candidates:
            return None, ""

        # Optional LLM planner only if both env vars are present
        llm_choice = await asyncio.to_thread(
            _llm_pick_candidate,
            goal=goal,
            milestone=milestone,
            route=route,
            candidates=fresh_candidates,
        )
        if llm_choice is not None:
            node, reason = llm_choice
            return _build_action_from_node(node), reason

        active_dialog = _has_open_dialog(ax_nodes)
        best_node: AXNodeInfo | None = None
        best_score = -1
        for node in fresh_candidates:
            score = _score_candidate(node, milestone, active_dialog=active_dialog)
            if score > best_score:
                best_score = score
                best_node = node

        if best_node is None or best_score <= 0:
            return None, ""

        action = _build_action_from_node(best_node)
        reason = f"milestone={milestone.get('intent')} matched {action['role']}('{action['name']}')"
        return action, _strip_middle_dots(reason)

    async def run(
        self,
        goal: str,
        *,
        initial_path: str | None = None,
        clear_auth: bool | None = None,
        max_steps: int = 12,
        interactive_wait_sec: float = 0.0,
        save_model_path: Path | None = None,
        model_id: str | None = None,
    ) -> dict[str, Any]:
        safe_goal = _strip_middle_dots(goal).strip()
        if not safe_goal:
            raise ValueError("goal is empty")
        parsed = parse_korean_goal(safe_goal)
        start_path = _norm_route(initial_path if initial_path is not None else parsed["initial_path"])
        do_clear_auth = bool(clear_auth if clear_auth is not None else parsed["clear_auth"])
        milestones: list[dict[str, Any]] = list(parsed["milestones"])

        page = self.session.page
        await page.goto(f"{self.session.base_url}{start_path}", wait_until="domcontentloaded", timeout=15000)
        if do_clear_auth:
            await page.evaluate("() => { localStorage.removeItem('accessToken'); sessionStorage.clear(); }")
            await page.reload(wait_until="networkidle", timeout=15000)
        await page.wait_for_timeout(350)

        current_route = _current_route(self.session)
        initial_ax_nodes = _redact_clean(await self.ax.dump_pretty(interactive_only=False))
        current_ax_nodes = initial_ax_nodes
        current_state_id = _make_state_id(0, current_route, current_ax_nodes, "initial")

        await self._emit_log("NL-AGENT", f"Start goal: {safe_goal}", detail=f"path={start_path} clear_auth={do_clear_auth}")
        await self._emit_vitals("nl-agent:initial")
        await self._notify_recorder("initial")

        steps: list[AgentStepRecord] = []
        tried_keys: set[tuple[str, str]] = set()
        action_done_for_ms: set[int] = set()
        dialog_seen_any = bool(_has_open_dialog(current_ax_nodes))
        milestone_idx = 0

        def _attach_hint(hint: dict[str, Any] | None) -> None:
            if not hint or not steps:
                return
            sanitized = _sanitize_ax_query(hint)
            if not sanitized:
                return
            if sanitized not in steps[-1].verified_hints:
                steps[-1].verified_hints.append(_redact_clean(sanitized))

        while len(steps) < max_steps:
            # 1) Human intervention has top priority
            if self.intervention_queue.should_finish():
                await self._emit_log("NL-AGENT", "Human requested finish.")
                break

            queued = self.intervention_queue.pop_next()
            if queued is not None:
                human_action: dict[str, Any] | None = None
                human_note = str(queued.get("note") or "")
                if queued.get("kind") == "tap":
                    human_action, hit_meta = await resolve_point_to_ax_query(
                        self.session, float(queued.get("nx", 0.5)), float(queued.get("ny", 0.5))
                    )
                    if hit_meta:
                        await self._emit_log(
                            "NL-HUMAN",
                            f"Resolved tap to {hit_meta.get('role')}('{hit_meta.get('name')}')",
                            detail=human_note,
                        )
                elif queued.get("kind") == "ax_click" and isinstance(queued.get("query"), dict):
                    human_action = dict(queued["query"])
                    human_action.setdefault("type", "ax_click")

                if human_action is None:
                    await self._emit_log("NL-HUMAN", "Tap did not match an interactive AX node.", level="warn")
                    continue

                try:
                    matches = await self.ax.query_all(human_action)
                    if len(matches) != 1 or not _allowed_target(matches[0]):
                        await self._emit_log("NL-HUMAN", "Ambiguous or unsafe target.", level="warn")
                        continue
                    # Bind a broad human query to the exact accessible name for later replay.
                    human_action = _build_action_from_node(matches[0])
                    click = await self._click_when_ready(human_action)
                except Exception as exc:  # noqa: BLE001
                    await self._emit_log("NL-HUMAN", f"Human click failed: {exc}", level="warn")
                    continue

                await page.wait_for_timeout(350)
                post_route = _current_route(self.session)
                post_ax = _redact_clean(await self.ax.dump_pretty(interactive_only=False))
                if _has_open_dialog(post_ax):
                    dialog_seen_any = True
                if milestone_idx < len(milestones):
                    pending = milestones[milestone_idx]
                    if (pending["kind"] == "action" and _allowed_target(matches[0], pending["intent"])
                            and _score_candidate(matches[0], pending, active_dialog=_has_open_dialog(current_ax_nodes)) > 0):
                        action_done_for_ms.add(milestone_idx)
                ev_name = _make_event_name(human_action, None, actor="human")
                to_state_id = _make_state_id(len(steps) + 1, post_route, post_ax, ev_name)
                steps.append(
                    AgentStepRecord(
                        step_index=len(steps),
                        actor="human",
                        from_route=current_route,
                        to_route=post_route,
                        from_state_id=current_state_id,
                        to_state_id=to_state_id,
                        event_name=ev_name,
                        action=_redact_clean(human_action),
                        reason=_strip_middle_dots(redact_sensitive(human_note or "human intervention")),
                        post_ax_nodes=post_ax,
                    )
                )
                current_route, current_ax_nodes, current_state_id = post_route, post_ax, to_state_id
                await self._emit_vitals(f"nl-agent:step-{len(steps)}")
                await self._notify_recorder(ev_name, click)
                continue

            # 2) Advance satisfied milestones
            while milestone_idx < len(milestones):
                ms = milestones[milestone_idx]
                satisfied, hint_node = self._check_milestone_satisfied(
                    ms,
                    current_ax_nodes,
                    action_done=(milestone_idx in action_done_for_ms),
                    dialog_was_seen=dialog_seen_any,
                )
                if satisfied:
                    _attach_hint(hint_node)
                    milestone_idx += 1
                    continue
                break

            if milestone_idx >= len(milestones):
                if interactive_wait_sec > 0:
                    deadline = time.time() + interactive_wait_sec
                    resumed = False
                    while time.time() < deadline:
                        if self.intervention_queue.should_finish():
                            break
                        if self.intervention_queue.pending_count() > 0:
                            resumed = True
                            break
                        await asyncio.sleep(0.15)
                    if resumed:
                        continue
                break

            # 3) Plan and execute next agent action for current milestone
            cur_ms = milestones[milestone_idx]
            if cur_ms.get("kind") == "verify":
                # Give async UI updates a brief chance to settle before stopping
                await page.wait_for_timeout(350)
                current_ax_nodes = _redact_clean(await self.ax.dump_pretty(interactive_only=False))
                satisfied, hint_node = self._check_milestone_satisfied(
                    cur_ms,
                    current_ax_nodes,
                    action_done=False,
                    dialog_was_seen=dialog_seen_any,
                )
                if satisfied:
                    _attach_hint(hint_node)
                    milestone_idx += 1
                    continue
                await self._emit_log(
                    "NL-AGENT",
                    f"Verification milestone not satisfied: {cur_ms.get('raw')}",
                    level="warn",
                )
                if interactive_wait_sec > 0:
                    await asyncio.sleep(min(0.4, interactive_wait_sec))
                    interactive_wait_sec = max(0.0, interactive_wait_sec - 0.4)
                    continue
                break

            action, reason = await self._pick_next_action(
                goal=safe_goal,
                milestone=cur_ms,
                route=current_route,
                ax_nodes=current_ax_nodes,
                tried_keys=tried_keys,
            )
            if action is None:
                await self._emit_log(
                    "NL-AGENT",
                    f"No matching AX candidate for milestone: {cur_ms.get('raw')}",
                    level="warn",
                )
                if interactive_wait_sec > 0:
                    await asyncio.sleep(min(0.4, interactive_wait_sec))
                    interactive_wait_sec = max(0.0, interactive_wait_sec - 0.4)
                    continue
                break

            tried_keys.add(_action_dedup_key(current_route, action))
            try:
                click = await self._click_when_ready(action)
            except Exception as exc:  # noqa: BLE001
                await self._emit_log("NL-AGENT", f"AX click failed: {exc}", level="warn")
                continue

            action_done_for_ms.add(milestone_idx)
            await page.wait_for_timeout(350)
            post_route = _current_route(self.session)
            post_ax = _redact_clean(await self.ax.dump_pretty(interactive_only=False))
            if _has_open_dialog(post_ax):
                dialog_seen_any = True

            ev_name = _make_event_name(action, cur_ms, actor="agent")
            to_state_id = _make_state_id(len(steps) + 1, post_route, post_ax, ev_name)
            steps.append(
                AgentStepRecord(
                    step_index=len(steps),
                    actor="agent",
                    from_route=current_route,
                    to_route=post_route,
                    from_state_id=current_state_id,
                    to_state_id=to_state_id,
                    event_name=ev_name,
                    action=_redact_clean(action),
                    reason=reason,
                    post_ax_nodes=post_ax,
                )
            )
            current_route, current_ax_nodes, current_state_id = post_route, post_ax, to_state_id
            await self._emit_log("NL-AGENT", f"Step {len(steps)}: {ev_name}", detail=reason)
            await self._emit_vitals(f"nl-agent:step-{len(steps)}")
            await self._notify_recorder(ev_name, click)

        # Post-loop milestone completion pass
        while milestone_idx < len(milestones):
            ms = milestones[milestone_idx]
            satisfied, hint_node = self._check_milestone_satisfied(
                ms,
                current_ax_nodes,
                action_done=(milestone_idx in action_done_for_ms),
                dialog_was_seen=dialog_seen_any,
            )
            if satisfied:
                _attach_hint(hint_node)
                milestone_idx += 1
                continue
            break

        model = export_trajectory_to_model(
            safe_goal,
            start_path,
            do_clear_auth,
            initial_ax_nodes,
            steps,
            model_id=model_id,
        )
        lint_errors = lint_model(model)

        saved_path_str: str | None = None
        if save_model_path is not None and steps and milestone_idx >= len(milestones) and not lint_errors:
            out_path = Path(save_model_path).resolve()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            with out_path.open("x", encoding="utf-8") as output:
                json.dump(model, output, indent=2, ensure_ascii=False)
                output.write("\n")
            saved_path_str = str(out_path)

        return {
            "goal": _strip_middle_dots(redact_sensitive(safe_goal)),
            "completed": milestone_idx >= len(milestones),
            "milestonesTotal": len(milestones),
            "milestonesDone": min(milestone_idx, len(milestones)),
            "modelId": model["id"],
            "savedModelPath": saved_path_str,
            "model": model,
            "stepCount": len(steps),
            "humanSteps": sum(1 for s in steps if s.actor == "human"),
            "agentSteps": sum(1 for s in steps if s.actor == "agent"),
            "lintErrors": [f.to_safe_dict() for f in lint_errors],
            "steps": [s.to_safe_dict() for s in steps],
        }
