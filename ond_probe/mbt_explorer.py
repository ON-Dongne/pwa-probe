from __future__ import annotations

import re
from typing import Any

from .config import Finding
from .session import ActiveSession

EXPLORABLE_ROLES = {"button", "link", "tab", "radio", "switch"}
UNSAFE_EXTERNAL_PATTERNS = ("tel:", "mailto:", "https://kauth.kakao.com", "http://kauth.kakao.com")


def _normalize_route_pattern(url: str, base_url: str) -> str:
    path = url.replace(base_url, "").split("?", 1)[0].split("#", 1)[0] or "/"
    return re.sub(r"/\d+(?=/|$)", "/:id", path)


async def _extract_state_and_actions(session: ActiveSession) -> tuple[str, str, list[dict[str, str]]]:
    """
    토스 Cake 핵심 아이디어:
    CSS 셀렉터를 전혀 쓰지 않고 CDP Accessibility Tree(AXTree)에서
    현재 화면 상태 시그니처와 조작 가능한 (role, name) 액션 후보를 추출한다.
    """
    route_pat = _normalize_route_pattern(session.page.url, session.base_url)
    ax_tree = await session.cdp.send("Accessibility.getFullAXTree")
    nodes = ax_tree.get("nodes", [])

    headings: list[str] = []
    actions: list[dict[str, str]] = []
    seen_actions: set[tuple[str, str]] = set()

    for node in nodes:
        if node.get("ignored"):
            continue
        role = str((node.get("role") or {}).get("value") or "").lower()
        name = str((node.get("name") or {}).get("value") or "").strip()
        if role == "heading" and name:
            headings.append(name[:18])
        elif role in EXPLORABLE_ROLES and name:
            # 비활성(disabled) 노드 제외
            props = {p.get("name"): (p.get("value") or {}).get("value") for p in node.get("properties", [])}
            if props.get("disabled") is True:
                continue
            key = (role, name)
            if key not in seen_actions:
                seen_actions.add(key)
                actions.append({"role": role, "name": name})

    heading_sig = headings[0] if headings else ""
    state_id = f"{route_pat}"
    state_label = f"{route_pat}" + (f" ({heading_sig})" if heading_sig else "")
    return state_id, state_label, actions


async def run_mbt_exploration(
    session: ActiveSession,
    *,
    max_steps: int = 20,
) -> tuple[list[Finding], dict[str, Any], str]:
    """
    접근성 트리 기반 모델 기반 테스트(MBT) 탐색기.
    미방문 (상태, role+name 액션) 전이를 우선 탐색하고 뒤로가기/새로고침을 섞어
    런타임 오류·빈 화면(Dead-end)·동적 가로 넘침 버그를 찾아내며 상태 전이 그래프를 생성한다.
    """
    findings: list[Finding] = []
    page = session.page

    await page.goto(f"{session.base_url}/", wait_until="networkidle", timeout=12000)
    await page.wait_for_timeout(300)

    state_labels: dict[str, str] = {}
    visited_edges: dict[tuple[str, str], str] = {}  # (from_state, action_desc) -> to_state
    trace_log: list[dict[str, str]] = []

    for step_idx in range(1, max_steps + 1):
        err_before = len(session.telemetry.page_errors)
        state_id, state_label, actions = await _extract_state_and_actions(session)
        state_labels[state_id] = state_label

        # 불변식 1: 빈 화면 / 먹통(Dead-end) 검사
        body_len = await page.evaluate("() => (document.body?.innerText || '').trim().length")
        if body_len == 0 and not actions:
            findings.append(
                Finding(
                    id=f"MBT-BLANK-SCREEN-{step_idx:02d}",
                    category="MBT",
                    severity="CRITICAL",
                    route=state_id,
                    title=f"상태 전이 탐색 중 빈 화면(먹통 상태) 발견 (`{state_id}`)",
                    detail=f"직전 경로: `{trace_log[-3:]}` 이후 텍스트와 접근성 인터랙티브 요소가 모두 사라졌습니다.",
                    evidence={"recentTrace": trace_log[-5:]},
                    spec_ref="탐색적 E2E 상태 도달성",
                    suggestion="해당 라우트 컴포넌트의 비동기 데이터 null 처리 및 라우터 리다이렉트를 확인하세요.",
                )
            )
            await page.goto(f"{session.base_url}/", wait_until="domcontentloaded")
            continue

        # 미방문 액션 우선 선택
        chosen: dict[str, str] | None = None
        for act in actions:
            act_key = f"{act['role']}:{act['name']}"
            if (state_id, act_key) not in visited_edges:
                chosen = act
                break

        # 현재 화면의 모든 액션을 이미 눌러봤다면 브라우저 '뒤로 가기' 또는 홈 복귀로 다른 분기 탐색
        if chosen is None:
            back_key = "nav:browser_back"
            if (state_id, back_key) not in visited_edges and state_id != "/":
                await page.go_back(wait_until="domcontentloaded", timeout=5000)
                await page.wait_for_timeout(250)
                next_id, next_label, _ = await _extract_state_and_actions(session)
                state_labels[next_id] = next_label
                visited_edges[(state_id, back_key)] = next_id
                trace_log.append({"step": str(step_idx), "from": state_id, "action": back_key, "to": next_id})
                continue
            break

        act_key = f"{chosen['role']}:{chosen['name']}"
        locator = page.get_by_role(chosen["role"], name=chosen["name"], exact=True)
        if await locator.count() == 0:
            locator = page.get_by_role(chosen["role"], name=chosen["name"])

        # 헌법 안전 가드: 실제 112 전화(tel:112)나 외부 카카오 인증 도메인 이탈은 클릭 대신 안전 기록만 남김
        href = ""
        if await locator.count() > 0:
            try:
                href = (await locator.first.get_attribute("href")) or ""
            except Exception:  # noqa: BLE001
                href = ""

        if any(href.startswith(p) for p in UNSAFE_EXTERNAL_PATTERNS):
            ext_target = f"external({href.split('?', 1)[0]})"
            state_labels[ext_target] = ext_target
            visited_edges[(state_id, act_key)] = ext_target
            trace_log.append({"step": str(step_idx), "from": state_id, "action": act_key, "to": ext_target})
            continue

        try:
            await locator.first.click(timeout=2500)
            await page.wait_for_timeout(320)
        except Exception as exc:  # noqa: BLE001
            # 다른 고정 요소에 가려 클릭이 타임아웃된 경우 = 실제 조작 불가 버그!
            err_msg = str(exc).splitlines()[0][:220]
            visited_edges[(state_id, act_key)] = state_id
            if "intercepts pointer events" in err_msg or "Timeout" in err_msg:
                findings.append(
                    Finding(
                        id=f"MBT-CLICK-BLOCKED-{step_idx:02d}",
                        category="MBT",
                        severity="HIGH",
                        route=state_id,
                        title=f"접근성 요소 `{act_key}` 클릭이 다른 레이어에 가로막혀 실패함",
                        detail=err_msg,
                        evidence={"state": state_id, "action": act_key, "recentTrace": trace_log[-3:]},
                        spec_ref="접근성 기반 E2E 조작 가능성 (Toss Cake)",
                        suggestion="고정 시트·토스트·하단 탭이 해당 버튼을 가리고 있지 않은지 z-index와 여백을 점검하세요.",
                    )
                )
            continue

        next_id, next_label, _ = await _extract_state_and_actions(session)
        state_labels[next_id] = next_label
        visited_edges[(state_id, act_key)] = next_id
        trace_log.append({"step": str(step_idx), "from": state_id, "action": act_key, "to": next_id})

        # 불변식 2: 액션 직후 미처리 예외 발생 여부
        if len(session.telemetry.page_errors) > err_before:
            latest_err = session.telemetry.page_errors[-1]["text"]
            findings.append(
                Finding(
                    id=f"MBT-TRANSITION-CRASH-{step_idx:02d}",
                    category="MBT",
                    severity="CRITICAL",
                    route=next_id,
                    title=f"`{state_id}`에서 `{act_key}` 실행 직후 런타임 오류 발생",
                    detail=latest_err,
                    evidence={"from": state_id, "action": act_key, "to": next_id},
                    spec_ref="상태 전이 안정성",
                )
            )

        # 불변식 3: 인터랙션 후 동적 가로 스크롤 발생 여부
        overflow = await page.evaluate("() => Math.round(document.documentElement.scrollWidth - window.innerWidth)")
        if overflow > 2:
            findings.append(
                Finding(
                    id=f"MBT-DYNAMIC-OVERFLOW-{step_idx:02d}",
                    category="MBT",
                    severity="MEDIUM",
                    route=next_id,
                    title=f"`{act_key}` 조작 이후 동적 가로 넘침({overflow}px) 발생",
                    detail=f"`{state_id}` -> `{next_id}` 전이 후 화면 폭 초과가 감지되었습니다.",
                    evidence={"from": state_id, "action": act_key, "overflowPx": overflow},
                    spec_ref="frontend/CLAUDE.md 360px 규칙",
                )
            )

    mermaid = _build_mermaid_graph(state_labels, visited_edges)
    summary = {
        "discoveredStates": len(state_labels),
        "traversedTransitions": len(visited_edges),
        "stepsExecuted": len(trace_log),
        "states": list(state_labels.keys()),
    }
    return findings, {"mbt_exploration": summary}, mermaid


def _build_mermaid_graph(
    state_labels: dict[str, str],
    visited_edges: dict[tuple[str, str], str],
) -> str:
    node_ids: dict[str, str] = {}
    lines = ["flowchart LR"]
    for idx, (st, label) in enumerate(state_labels.items(), 1):
        nid = f"S{idx}"
        node_ids[st] = nid
        safe_label = label.replace('"', "'")
        lines.append(f'  {nid}["{safe_label}"]')

    for (src, act), dst in visited_edges.items():
        s_id = node_ids.get(src)
        d_id = node_ids.get(dst)
        if not s_id or not d_id:
            continue
        short_act = act.replace('"', "'")
        if len(short_act) > 26:
            short_act = short_act[:25] + "…"
        lines.append(f'  {s_id} -->|"{short_act}"| {d_id}')
    return "\n".join(lines)
