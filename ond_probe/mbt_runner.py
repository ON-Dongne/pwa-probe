"""
토스 TMC25 『케이크(CAKE)』 방식 선언형 상태 머신(XState-style JSON Model-Based Testing) 엔진.

핵심 원칙:
  1. 시나리오를 절차형 파이썬 코드로 하드코딩하지 않고, JSON 상태 머신(`states` + `on` 전이 그래프)으로 선언한다.
  2. 그래프 내 모든 전이 엣지(Edge Coverage)를 BFS 최단 경로 계획으로 자동 순회한다.
  3. 모든 요소 클릭과 상태 검증(`required_ax`, `forbidden_ax`, `min_size`, `states`)은 CSS 셀렉터 없이
     100% `PureAXEngine`(CDP Accessibility Tree)과 `AndroidUIAutomator`(실기기 OS 접근성 트리)로만 수행한다.
"""
from __future__ import annotations

import asyncio
from collections import deque
import json
from pathlib import Path
import re
import time
from typing import Any

from .android_uiauto import AndroidUIAutomator
from .ax_engine import KNOWN_AX_ROLES, PureAXEngine, canon_role
from .config import ARTIFACT_DIR, REPORTS_DIR, Finding
from .replay_recorder import FailureReplayRecorder
from .self_healer import FailureContext, SelfHealingAnalyzer
from .session import ActiveSession

# 헌법 III 준수: 모델 JSON에 원좌표를 직접 적지 않고 프리셋 이름으로만 참조
GEO_PRESETS: dict[str, dict[str, float]] = {
    "seed_yeoksam": {"latitude": 37.5006, "longitude": 127.0364, "accuracy": 10.0},
    "far_30km": {"latitude": 37.4563, "longitude": 126.7052, "accuracy": 10.0},
}


Edge = tuple[str, str, str]  # (출발 상태, 이벤트, 도착 상태)


def model_edges(model: dict[str, Any]) -> list[Edge]:
    """모델에 선언된 전이를 모두 꺼낸다. 없는 상태를 가리키는 전이는 모델 오류로 바로 알린다."""
    states: dict[str, Any] = model.get("states", {})
    if str(model.get("initial")) not in states:
        raise ValueError(f"initial 상태 `{model.get('initial')}`가 states에 없습니다.")
    edges: list[Edge] = []
    for s_name, s_def in states.items():
        for ev_name, tr in (s_def.get("on") or {}).items():
            dst = str(tr["target"])
            if dst not in states:
                raise ValueError(f"`{s_name}` --({ev_name})--> `{dst}`: 도착 상태가 states에 없습니다.")
            edges.append((s_name, ev_name, dst))
    return edges


def _iter_ax_queries(model: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """모델 안의 접근성 쿼리를 (위치, 쿼리)로 모두 꺼낸다. within 안의 역할도 함께 본다."""
    out: list[tuple[str, dict[str, Any]]] = []

    def add(where: str, q: Any) -> None:
        if not isinstance(q, dict):
            return
        out.append((where, q))
        if isinstance(q.get("within"), dict):
            out.append((f"{where}.within", q["within"]))

    for s_name, s_def in (model.get("states") or {}).items():
        for key in ("required_ax", "forbidden_ax"):
            for i, q in enumerate(s_def.get(key) or [], 1):
                add(f"{s_name}.{key}[{i}]", q)
        add(f"{s_name}.screenshot_node", s_def.get("screenshot_node"))
        for ev_name, tr in (s_def.get("on") or {}).items():
            act = tr.get("action") or {}
            if act.get("type", "ax_click") == "ax_click":
                add(f"{s_name}.on.{ev_name}", act)
                add(f"{s_name}.on.{ev_name}.fallback_ax", act.get("fallback_ax"))
    return out


def lint_model(model: dict[str, Any]) -> list[Finding]:
    """
    실행 전에 모델 오타를 잡는다. 트리에 없는 역할 이름은 required_ax에선 늘 실패로,
    forbidden_ax에선 늘 '노출 없음'으로 나와 검사가 조용히 무력해진다.
    """
    findings: list[Finding] = []
    model_id = str(model.get("id", "mbt-model"))
    for where, q in _iter_ax_queries(model):
        roles = q.get("role")
        for r in roles if isinstance(roles, list) else [roles]:
            if r and canon_role(r) not in KNOWN_AX_ROLES:
                findings.append(
                    Finding(
                        id=f"MBT-MODEL-ROLE-{where}",
                        category="MBT",
                        severity="HIGH",
                        route="-",
                        title=f"[모델 오류] `{where}`의 역할 `{r}`은 CDP 접근성 트리에 없는 이름",
                        detail="이 쿼리는 어떤 노드와도 맞지 않습니다. `python probe.py ax-dump`로 실제 역할 이름을 확인하세요.",
                        spec_ref=f"MBT `{model_id}`",
                    )
                )
    return findings


_TASK_DONE_CACHE: dict[str, set[str]] = {}


def _done_tasks(spec_prefix: str) -> set[str] | None:
    """artifact/specs/<번호>-*/tasks.md에서 [X]로 체크된 작업 번호를 읽는다. 파일이 없으면 None."""
    if spec_prefix in _TASK_DONE_CACHE:
        return _TASK_DONE_CACHE[spec_prefix]
    files = sorted((ARTIFACT_DIR / "specs").glob(f"{spec_prefix}-*/tasks.md"))
    if not files:
        return None
    done = set(re.findall(r"^\s*-\s*\[[xX]\]\s*(T\d+)\b", files[0].read_text(encoding="utf-8"), flags=re.M))
    _TASK_DONE_CACHE[spec_prefix] = done
    return done


def unfinished_tasks(refs: list[str]) -> list[str]:
    """`["001:T047", ...]` 중 tasks.md에서 아직 체크되지 않은 작업만 돌려준다. tasks.md를 못 찾으면 미완료로 보지 않는다."""
    left: list[str] = []
    for ref in refs:
        prefix, _, task = str(ref).partition(":")
        done = _done_tasks(prefix)
        if done is not None and task not in done:
            left.append(ref)
    return left


def shortest_route(edges: list[Edge], start: str, goal: str, banned: set[Edge]) -> list[Edge] | None:
    """start에서 goal 상태까지 banned 전이를 피해서 가는 가장 짧은 전이 목록. 못 가면 None."""
    if start == goal:
        return []
    q: deque[tuple[str, list[Edge]]] = deque([(start, [])])
    visited = {start}
    while q:
        cur, path = q.popleft()
        for e in edges:
            if e[0] != cur or e in banned:
                continue
            if e[2] == goal:
                return path + [e]
            if e[2] not in visited:
                visited.add(e[2])
                q.append((e[2], path + [e]))
    return None


class DeclarativeMBTRunner:
    """선언형 JSON 상태 머신을 PureAXEngine + CDP + AndroidUIAutomator로 실행·검증한다."""

    def __init__(self, session: ActiveSession) -> None:
        self.session = session
        self.ax = PureAXEngine(session.cdp)
        self.os_ui = AndroidUIAutomator(session.adb) if session.adb else None
        self.recent_api_headers: dict[str, dict[str, str]] = {}
        self.recent_api_statuses: dict[str, int] = {}
        self.last_search_session_id: int | None = None
        self.active_route_patterns: list[str] = []
        self.disposable_alert_id: int | None = None
        self.vitals_samples: list[dict[str, Any]] = []
        self.recorder = FailureReplayRecorder()
        self._failures: list[FailureContext] = []
        self._replays: list[dict[str, Any]] = []
        self._diagnostic_errors: list[str] = []

    async def _record_failure(self, model_id: str, label: str, findings: list[Finding]) -> None:
        from .live_hub import LIVE_HUB

        real = [f for f in findings if not f.id.startswith("MBT-PENDING-")]
        if not real:
            return
        try:
            snapshot = await self.ax.dump_pretty()
        except Exception as exc:
            self._diagnostic_errors.append(f"AX snapshot: {type(exc).__name__}")
            snapshot = []
        missing = [f for f in real if f.evidence.get("failedQuery")]
        replay_id = ""
        try:
            meta = await self.recorder.save_failure_bundle(
                self.session, model_id=model_id, edge_or_step=label,
                failed_query=missing[0].evidence["failedQuery"] if missing else None,
                error_detail=real[0].detail, findings=real, ax_snapshot=snapshot,
            )
            replay_id = meta["replayId"]
            entry = {key: meta[key] for key in (
                "replayId", "edgeOrStep", "htmlRelPath", "gifRelPath", "htmlUrl", "gifUrl", "frameCount"
            )}
            self._replays.append(entry)
            for finding in real:
                finding.evidence["replayId"] = replay_id
            if LIVE_HUB.enabled:
                LIVE_HUB.emit("replay", entry)
        except Exception as exc:
            self._diagnostic_errors.append(f"Replay: {type(exc).__name__}")
        for finding in missing:
            info = finding.evidence
            self._failures.append(FailureContext(
                where=info["where"], state_name=info["state"], event_name=info.get("event"),
                failed_query=info["failedQuery"], error_detail=finding.detail,
                route=self.session.page.url.split("?", 1)[0], ax_snapshot=snapshot, replay_id=replay_id,
            ))

    async def _clear_custom_routes(self) -> None:
        while self.active_route_patterns:
            pat = self.active_route_patterns.pop()
            try:
                await self.session.page.unroute(pat)
            except Exception:  # noqa: BLE001
                pass

    async def run_model_file(self, model_path: Path) -> tuple[list[Finding], dict[str, Any], str]:
        model = json.loads(model_path.read_text(encoding="utf-8"))
        return await self.run_model(model)

    async def _reset_to_initial(self, model: dict[str, Any]) -> None:
        await self._clear_custom_routes()
        setup = model.get("setup") or {}
        geo_preset = setup.get("geolocation_preset", "seed_yeoksam")
        if geo_preset in GEO_PRESETS:
            try:
                await self.session.context.set_geolocation(GEO_PRESETS[geo_preset])
            except Exception:  # noqa: BLE001
                pass
            try:
                await self.session.cdp.send("Emulation.setGeolocationOverride", GEO_PRESETS[geo_preset])
            except Exception:  # noqa: BLE001
                pass

        init_path = setup.get("initial_path", "/")
        await self.session.page.goto(f"{self.session.base_url}{init_path}", wait_until="domcontentloaded", timeout=15000)
        if setup.get("clear_auth", True):
            await self.session.page.evaluate("() => { localStorage.removeItem('accessToken'); sessionStorage.clear(); }")
            await self.session.page.reload(wait_until="networkidle", timeout=15000)
        await self.session.page.wait_for_timeout(350)

        if self.os_ui and setup.get("auto_allow_os_permission", True):
            self.os_ui.handle_os_permission(allow=True)

    async def _verify_state(
        self,
        model_id: str,
        state_name: str,
        state_def: dict[str, Any],
    ) -> list[Finding]:
        findings: list[Finding] = []
        page = self.session.page
        spec_default = state_def.get("spec_ref", f"MBT Model `{model_id}` state `{state_name}`")

        # 비동기 렌더링 안정화 폴링: required_ax가 모두 나타날 때까지 기다린다.
        # 지도 핀처럼 늦게 뜨는 요소가 있어 첫 요소만 보면 느린 기기(에뮬레이터)에서 가끔 놓친다
        req_ax_list: list[dict[str, Any]] = state_def.get("required_ax") or []
        if req_ax_list:
            deadline = time.time() + (8.0 if self.session.target == "adb" else 1.6)
            while time.time() < deadline:
                snap = await self.ax.snapshot()
                if all(any(n.matches(q) for n in snap) for q in req_ax_list):
                    break
                await page.wait_for_timeout(120)

        actual_path = page.url.replace(self.session.base_url, "").split("?", 1)[0] or "/"
        url_regex = state_def.get("url_regex")
        if url_regex and not re.search(str(url_regex), actual_path):
            findings.append(
                Finding(
                    id=f"MBT-URL-{model_id}-{state_name}",
                    category="MBT",
                    severity="HIGH",
                    route=actual_path,
                    title=f"[상태 `{state_name}`] 기대 URL 패턴(`{url_regex}`) 불일치 (실제: `{actual_path}`)",
                    detail=f"상태 전이 후 도달한 경로가 모델 정의와 다릅니다.",
                    spec_ref=spec_default,
                )
            )
            return findings

        # 1) 필수 접근성 노드(required_ax) 및 최소 터치 크기(min_size) 검증 — CSS 셀렉터 0%
        for idx, q in enumerate(req_ax_list, 1):
            matches = await self.ax.query_all(q)
            rule_ref = q.get("spec_ref", spec_default)
            q_left = unfinished_tasks(q.get("pending_until") or [])
            if not matches and q_left:
                findings.append(
                    Finding(
                        id=f"MBT-PENDING-REQ-AX-{state_name}-{idx:02d}",
                        category="A11Y",
                        severity="INFO",
                        route=actual_path,
                        title=f"[구현 전 {', '.join(q_left)}] [상태 `{state_name}`] `{q.get('role')}` (`{q.get('name') or q.get('name_contains') or q.get('name_regex')}`) 아직 없음",
                        detail="tasks.md에서 이 작업이 체크되면 같은 결과가 필수 노드 미검출(HIGH)로 바뀝니다.",
                        spec_ref=rule_ref,
                    )
                )
                continue
            if not matches:
                findings.append(
                    Finding(
                        id=f"MBT-REQ-AX-{state_name}-{idx:02d}",
                        category="A11Y",
                        severity=q.get("severity", "HIGH"),
                        route=actual_path,
                        title=f"[상태 `{state_name}`] 필수 접근성 노드 미검출: `{q.get('role')}` (`{q.get('name') or q.get('name_contains') or q.get('name_regex')}`)",
                        detail=f"CDP Accessibility Tree에서 요구된 노드 조건 {q}를 만족하는 요소를 찾지 못했습니다.",
                        spec_ref=rule_ref,
                        evidence={"where": f"states.{state_name}.required_ax[{idx - 1}]",
                                  "state": state_name, "failedQuery": q},
                        suggestion="요소가 화면에 렌더링되었는지, 그리고 시맨틱 역할(role)과 접근성 이름(aria-label/텍스트)이 부여되었는지 확인하세요.",
                    )
                )
                continue

            min_size = q.get("min_size")
            if isinstance(min_size, list) and len(min_size) == 2:
                box = await self.ax.get_box(matches[0])
                if box and (box.width < float(min_size[0]) - 0.5 or box.height < float(min_size[1]) - 0.5):
                    findings.append(
                        Finding(
                            id=f"MBT-AX-SIZE-{state_name}-{idx:02d}",
                            category="UI",
                            severity="MEDIUM",
                            route=actual_path,
                            title=f"[상태 `{state_name}`] `{matches[0].role}('{matches[0].name}')` 터치 영역 미달 ({box.width}x{box.height}px < {min_size[0]}x{min_size[1]}px)",
                            detail=f"선언된 최소 터치 크기({min_size[0]}x{min_size[1]}px)보다 작습니다.",
                            spec_ref=rule_ref,
                        )
                    )

        # 2) 금지 접근성 노드(forbidden_ax) 검증 (예: 404/해제 화면에서 실종자 사진·3D 컨트롤 노출 금지)
        for idx, fq in enumerate(state_def.get("forbidden_ax") or [], 1):
            leaked = await self.ax.query_all(fq)
            if leaked:
                findings.append(
                    Finding(
                        id=f"MBT-FORBIDDEN-AX-{state_name}-{idx:02d}",
                        category="PRIVACY",
                        severity=fq.get("severity", "CRITICAL"),
                        route=actual_path,
                        title=f"[상태 `{state_name}`] 노출 금지된 접근성 요소가 잔류함: `{leaked[0].role}('{leaked[0].name}')`",
                        detail=f"해제/종료/권한차단 상태에서 사라져야 할 요소({fq})가 AXTree에 남아 있습니다.",
                        spec_ref=fq.get("spec_ref", spec_default),
                    )
                )

        # 3) HTTP 응답 헤더 / 상태 불변식 (예: Cache-Control: no-store)
        for ha in state_def.get("http_assertions") or []:
            pat = str(ha.get("path_regex", ""))
            matched_hdrs = None
            for recorded_path, hdrs in reversed(list(self.recent_api_headers.items())):
                if re.search(pat, recorded_path):
                    matched_hdrs = hdrs
                    break
            if matched_hdrs is not None and "header_contains" in ha:
                for hk, hv in ha["header_contains"].items():
                    actual_hv = matched_hdrs.get(hk.lower(), "")
                    if str(hv).lower() not in actual_hv.lower():
                        findings.append(
                            Finding(
                                id=f"MBT-HTTP-HDR-{state_name}",
                                category="PRIVACY",
                                severity="HIGH",
                                route=actual_path,
                                title=f"[상태 `{state_name}`] API `{pat}` 응답 헤더 `{hk}: {hv}` 누락 (실제: `{actual_hv}`)",
                                detail="민감 경보/수색 응답 캐시 방지 계약 위반입니다.",
                                spec_ref=ha.get("spec_ref", spec_default),
                            )
                        )

        # 4) 단말 런타임/스토리지/3D 마네킹 불변식 (예: 해제 후 pendingTracks 큐 0건, activeWatchCount == 0, __figure3d 상태)
        rt_assert = state_def.get("runtime_assertions")
        if isinstance(rt_assert, dict):
            if "figure3d_mode" in rt_assert:
                f3d_deadline = time.time() + 4.0
                while time.time() < f3d_deadline:
                    cur_mode = await page.evaluate("() => window.__figure3d ? window.__figure3d.mode : null")
                    if cur_mode and cur_mode != "loading":
                        break
                    await page.wait_for_timeout(120)

            rt_actual = await page.evaluate(
                """() => {
                  const snap = window.__ondProbe ? window.__ondProbe.getSnapshot() : {};
                  const f3d = window.__figure3d || null;
                  return {
                    activeWatchCount: snap.activeWatchCount || 0,
                    wakeLockActive: Boolean(snap.wakeLockActive),
                    sessionKeys: Object.keys(sessionStorage),
                    figure3dPresent: Boolean(f3d),
                    figure3dMode: f3d ? f3d.mode : null,
                    figure3dWalking: f3d ? Boolean(f3d.walking) : false,
                    figure3dAgeGroup: f3d ? f3d.ageGroup : null,
                    figure3dOutfit: f3d ? f3d.outfit : null,
                    canvasCount: document.querySelectorAll('canvas').length,
                  };
                }"""
            )
            absent_prefix = rt_assert.get("session_absent_prefix")
            if absent_prefix:
                rem = [k for k in rt_actual["sessionKeys"] if k.startswith(str(absent_prefix))]
                if rem:
                    findings.append(
                        Finding(
                            id=f"MBT-STORAGE-REMAIN-{state_name}",
                            category="PRIVACY",
                            severity="CRITICAL",
                            route=actual_path,
                            title=f"[상태 `{state_name}`] 파기되어야 할 `sessionStorage` 키 잔류 ({len(rem)}건)",
                            detail=f"`{absent_prefix}*` 키가 즉시 삭제되지 않았습니다.",
                            spec_ref=rt_assert.get("spec_ref", spec_default),
                        )
                    )
            if "active_watch_count" in rt_assert and rt_actual["activeWatchCount"] != rt_assert["active_watch_count"]:
                findings.append(
                    Finding(
                        id=f"MBT-WATCH-COUNT-{state_name}",
                        category="TRACK",
                        severity="HIGH",
                        route=actual_path,
                        title=f"[상태 `{state_name}`] GPS `activeWatchCount` 불일치 (기대={rt_assert['active_watch_count']}, 실제={rt_actual['activeWatchCount']})",
                        detail="수색 위치 감시 시작 또는 즉시 중단 조건이 충족되지 않았습니다.",
                        spec_ref=rt_assert.get("spec_ref", spec_default),
                    )
                )
            if "figure3d_present" in rt_assert and rt_actual["figure3dPresent"] != bool(rt_assert["figure3d_present"]):
                findings.append(
                    Finding(
                        id=f"MBT-FIG3D-PRESENT-{state_name}",
                        category="PERF",
                        severity="HIGH",
                        route=actual_path,
                        title=f"[상태 `{state_name}`] `__figure3d` 존재 여부 불일치 (기대={rt_assert['figure3d_present']}, 실제={rt_actual['figure3dPresent']})",
                        detail="3D 마네킹 마운트 또는 언마운트 정리 계약이 어긋났습니다.",
                        spec_ref=rt_assert.get("spec_ref", spec_default),
                    )
                )
            if "figure3d_mode" in rt_assert and rt_actual["figure3dMode"] != rt_assert["figure3d_mode"]:
                findings.append(
                    Finding(
                        id=f"MBT-FIG3D-MODE-{state_name}",
                        category="UI",
                        severity="HIGH",
                        route=actual_path,
                        title=f"[상태 `{state_name}`] 3D 표시 모드 불일치 (기대={rt_assert['figure3d_mode']}, 실제={rt_actual['figure3dMode']})",
                        detail="GLB 마네킹 로드 또는 도형 인형 폴백 모드가 명세와 다릅니다.",
                        spec_ref=rt_assert.get("spec_ref", spec_default),
                    )
                )
            if "figure3d_walking" in rt_assert and rt_actual["figure3dWalking"] != bool(rt_assert["figure3d_walking"]):
                findings.append(
                    Finding(
                        id=f"MBT-FIG3D-WALK-{state_name}",
                        category="UI",
                        severity="HIGH",
                        route=actual_path,
                        title=f"[상태 `{state_name}`] 3D 제자리걸음 상태 불일치 (기대={rt_assert['figure3d_walking']}, 실제={rt_actual['figure3dWalking']})",
                        detail="006 마네킹 자동 걷기 루프(AnimationMixer) 조건이 충족되지 않았습니다.",
                        spec_ref=rt_assert.get("spec_ref", spec_default),
                    )
                )
            if "figure3d_age_group" in rt_assert and rt_actual["figure3dAgeGroup"] != rt_assert["figure3d_age_group"]:
                findings.append(
                    Finding(
                        id=f"MBT-FIG3D-AGE-{state_name}",
                        category="UI",
                        severity="HIGH",
                        route=actual_path,
                        title=f"[상태 `{state_name}`] 3D 연령 구간 불일치 (기대={rt_assert['figure3d_age_group']}, 실제={rt_actual['figure3dAgeGroup']})",
                        detail="006 5연령 마네킹 매핑 규칙과 다릅니다.",
                        spec_ref=rt_assert.get("spec_ref", spec_default),
                    )
                )
            if isinstance(rt_assert.get("figure3d_outfit_contains"), dict):
                actual_outfit = rt_actual.get("figure3dOutfit") or {}
                mismatches = {
                    ok: (ov, actual_outfit.get(ok))
                    for ok, ov in rt_assert["figure3d_outfit_contains"].items()
                    if actual_outfit.get(ok) != ov
                }
                if mismatches:
                    findings.append(
                        Finding(
                            id=f"MBT-FIG3D-OUTFIT-{state_name}",
                            category="UI",
                            severity="HIGH",
                            route=actual_path,
                            title=f"[상태 `{state_name}`] 3D 의상 파츠 조립 불일치: {mismatches}",
                            detail=f"실제 조립 파츠: {actual_outfit}",
                            spec_ref=rt_assert.get("spec_ref", spec_default),
                        )
                    )
            if "max_canvas_count" in rt_assert and rt_actual["canvasCount"] > int(rt_assert["max_canvas_count"]):
                findings.append(
                    Finding(
                        id=f"MBT-CANVAS-LEAK-{state_name}",
                        category="PERF",
                        severity="HIGH",
                        route=actual_path,
                        title=f"[상태 `{state_name}`] 잔여 Canvas 수 초과 (기대<={rt_assert['max_canvas_count']}, 실제={rt_actual['canvasCount']})",
                        detail="상세 화면 이탈 뒤 WebGL 캔버스가 정리되지 않았습니다.",
                        spec_ref=rt_assert.get("spec_ref", spec_default),
                    )
                )

        # 5) TMC25식 순수 CDP 노드 클립 스크린샷 캡처 (선언된 경우)
        shot_cfg = state_def.get("screenshot_node")
        if isinstance(shot_cfg, dict) and shot_cfg.get("filename"):
            out_file = REPORTS_DIR / "screenshots" / str(shot_cfg["filename"])
            await self.ax.capture_node_screenshot(shot_cfg, out_file)

        # 6) 비가시 엔지니어링 센서 샘플링 (CLS 흔들림 요소/좌표, INP, LongTask/TBT, JS Heap, WebGL GPU, 1px 넘침/가림)
        try:
            from .vitals_sensor import sample_invisible_vitals

            v_sample = await sample_invisible_vitals(
                self.session,
                label=f"{model_id}:{state_name}",
                emit_live=True,
            )
            self.vitals_samples.append(v_sample)
            if v_sample["cls"] > 0.1:
                findings.append(
                    Finding(
                        id=f"MBT-CLS-HIGH-{state_name}",
                        category="PERF",
                        severity="MEDIUM",
                        route=actual_path,
                        title=f"[상태 `{state_name}`] 누적 레이아웃 밀림(CLS={v_sample['cls']} > 0.1) 감지",
                        detail="비동기 렌더링 중 화면 요소가 흔들려 오터치를 유발할 수 있습니다.",
                        evidence={"cls": v_sample["cls"], "recentShifts": v_sample["newShifts"]},
                        spec_ref="Core Web Vitals (CLS <= 0.1)",
                    )
                )
            if v_sample["overflowPx"] > 1.0 and not actual_path.startswith("/admin"):
                findings.append(
                    Finding(
                        id=f"MBT-OVERFLOW-{state_name}",
                        category="UI",
                        severity="HIGH",
                        route=actual_path,
                        title=f"[상태 `{state_name}`] 360px 뷰포트 가로 넘침 감지 (+{v_sample['overflowPx']}px)",
                        detail="모바일 폭 바깥으로 삐져나간 요소가 있습니다.",
                        spec_ref="frontend/CLAUDE.md (360px 가로 넘침 금지)",
                    )
                )
        except Exception:  # noqa: BLE001
            pass

        return findings

    async def _execute_action(self, action: dict[str, Any]) -> None:
        atype = str(action.get("type", "ax_click"))
        page = self.session.page

        if atype == "ax_click":
            try:
                tap = await self.ax.click(action)
            except LookupError:
                fb = action.get("fallback_ax")
                if isinstance(fb, dict):
                    tap = await self.ax.click(fb)
                else:
                    raise
            if tap and "box" in tap:
                box = tap["box"]
                self.recorder.record_tap({
                    "role": tap["role"], "name": tap["name"], "x": box["cx"], "y": box["cy"],
                    "box": {"left": box["cx"] - box["width"] / 2, "top": box["cy"] - box["height"] / 2,
                            "width": box["width"], "height": box["height"]},
                })
            await page.wait_for_timeout(int(action.get("wait_ms", 300)))

        elif atype == "navigate":
            raw_path = str(action["path"])
            if "{disposable_alert_id}" in raw_path:
                if self.disposable_alert_id is None:
                    raise RuntimeError("생성된 임시 모의 경보 ID(`disposable_alert_id`)가 없습니다.")
                raw_path = raw_path.replace("{disposable_alert_id}", str(self.disposable_alert_id))
            await page.goto(f"{self.session.base_url}{raw_path}", wait_until="networkidle", timeout=12000)
            await page.wait_for_timeout(int(action.get("wait_ms", 250)))

        elif atype == "demo_login":
            role = str(action.get("role", "USER"))
            slot = int(action.get("slot", 1))
            nav_path = str(action.get("path", "/"))
            ok = await page.evaluate(
                """async ({ role, slot }) => {
                  const res = await fetch('/api/auth/demo', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ role, slot }),
                  });
                  if (!res.ok) return false;
                  const data = await res.json();
                  if (data && data.accessToken) {
                    localStorage.setItem('accessToken', data.accessToken);
                    return true;
                  }
                  return false;
                }""",
                {"role": role, "slot": slot},
            )
            if not ok:
                raise RuntimeError(f"시연용 로그인(`/api/auth/demo`, role={role}) 호출에 실패했습니다.")
            await page.goto(f"{self.session.base_url}{nav_path}", wait_until="networkidle", timeout=12000)
            await page.wait_for_timeout(int(action.get("wait_ms", 350)))

        elif atype == "mock_alert_detail":
            alert_id = int(action.get("alert_id", 90301))
            overrides: dict[str, Any] = dict(action.get("overrides") or {})
            base_fixture: dict[str, Any] = {
                "alertId": alert_id,
                "source": "DISASTER_SMS",
                "sources": ["DISASTER_SMS"],
                "sourceLabel": "행정안전부 긴급재난문자",
                "isTest": False,
                "joinable": True,
                "status": "ACTIVE",
                "coordPrecision": "EXACT",
                "regionName": "서울특별시 강남구",
                "lastSeenAddr": "강남구 역삼동 인근",
                "lastSeenLat": 37.5006,
                "lastSeenLng": 127.0364,
                "issuedAt": "2026-12-23T09:00:00+09:00",
                "rawMessage": "[실종경보] 강남구에서 실종된 김○○ 씨(남, 72세)를 찾습니다. 168cm, 보통 체형, 회색 가디건, 남색 슬랙스, 검정 구두, 안경, 지팡이.",
                "missingPerson": {
                    "nameMasked": "김○○",
                    "gender": "M",
                    "age": 72,
                    "missingAt": "2026-12-23T08:30:00+09:00",
                    "photoUrl": None,
                },
                "appearance": {
                    "extractStatus": "SUCCESS",
                    "heightCm": 168,
                    "bodyType": {"text": "보통", "level": "AVERAGE"},
                    "top": {"text": "회색 가디건", "colorKey": "gray"},
                    "bottom": {"text": "남색 슬랙스", "colorKey": "navy"},
                    "shoes": {"text": "검정 구두", "colorKey": "black"},
                    "features": "안경, 지팡이",
                },
            }
            for k, v in overrides.items():
                if isinstance(v, dict) and isinstance(base_fixture.get(k), dict):
                    merged = dict(base_fixture[k])
                    merged.update(v)
                    base_fixture[k] = merged
                else:
                    base_fixture[k] = v

            detail_pat = f"**/api/alerts/{alert_id}"
            density_pat = f"**/api/alerts/{alert_id}/density*"

            async def _fulfill_detail(route: Any) -> None:
                await route.fulfill(
                    status=200,
                    headers={"Cache-Control": "no-store"},
                    content_type="application/json",
                    body=json.dumps(base_fixture, ensure_ascii=False),
                )

            async def _fulfill_density(route: Any) -> None:
                await route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"alertId": alert_id, "updatedAt": "2026-12-23T09:05:00+09:00", "cells": []}),
                )

            await page.route(density_pat, _fulfill_density)
            await page.route(detail_pat, _fulfill_detail)
            self.active_route_patterns.extend([density_pat, detail_pat])
            await page.goto(f"{self.session.base_url}/alerts/{alert_id}", wait_until="networkidle", timeout=12000)
            await page.wait_for_timeout(int(action.get("wait_ms", 450)))

        elif atype == "set_block_glb":
            blocked = bool(action.get("blocked", True))
            glb_pat = "**/*.glb"
            try:
                await page.unroute(glb_pat)
            except Exception:  # noqa: BLE001
                pass
            if glb_pat in self.active_route_patterns:
                self.active_route_patterns.remove(glb_pat)
            if blocked:
                async def _abort_glb(route: Any) -> None:
                    await route.abort()

                await page.route(glb_pat, _abort_glb)
                self.active_route_patterns.append(glb_pat)
            if action.get("path"):
                await page.goto(f"{self.session.base_url}{action['path']}", wait_until="networkidle", timeout=12000)
                await page.wait_for_timeout(int(action.get("wait_ms", 450)))

        elif atype == "create_disposable_mock_alert":
            # 시드 경보(#1)를 훼손하지 않고 005 공식 해제/원자료 파기를 검증하기 위한 일회용 TEST 경보 생성
            created_id = await page.evaluate(
                """async () => {
                  const token = localStorage.getItem('accessToken');
                  if (!token) return null;
                  const payload = {
                    lastSeenLat: 37.5012,
                    lastSeenLng: 127.0371,
                    lastSeenAddr: '역삼역 시연 검증 지점',
                    rawMessage: '[실종경보] 역삼역 인근에서 실종된 박○○ 씨(여, 68세)를 찾습니다. 160cm, 보통 체형, 파란 점퍼, 검정 바지.',
                    missingAt: new Date(Date.now() - 1800 * 1000).toISOString(),
                    missingPerson: { nameMasked: '박○○', gender: 'F', age: 68 },
                  };
                  const fd = new FormData();
                  fd.append('data', new Blob([JSON.stringify(payload)], { type: 'application/json' }));
                  const res = await fetch('/api/admin/alerts/mock', {
                    method: 'POST',
                    headers: { Authorization: `Bearer ${token}` },
                    body: fd,
                  });
                  if (!res.ok) return null;
                  const data = await res.json();
                  return data && data.alertId ? Number(data.alertId) : null;
                }"""
            )
            if not created_id or int(created_id) == 1:
                raise RuntimeError(f"일회용 모의 경보(`/api/admin/alerts/mock`) 생성 실패: {created_id}")
            self.disposable_alert_id = int(created_id)
            if action.get("select_in_admin", True):
                await page.goto(f"{self.session.base_url}/admin", wait_until="networkidle", timeout=12000)
                await page.wait_for_timeout(450)
                await page.evaluate(
                    """(aid) => {
                      const sel = document.querySelector('select[aria-label="관제 대상 경보 선택"]');
                      if (!sel) return false;
                      sel.value = String(aid);
                      sel.dispatchEvent(new Event('change', { bubbles: true }));
                      return true;
                    }""",
                    self.disposable_alert_id,
                )
                await page.wait_for_timeout(350)

        elif atype == "browser_back":
            await page.go_back(wait_until="domcontentloaded", timeout=8000)
            await page.wait_for_timeout(250)

        elif atype == "set_geolocation":
            preset = str(action.get("preset", "seed_yeoksam"))
            if preset in GEO_PRESETS:
                try:
                    await self.session.context.set_geolocation(GEO_PRESETS[preset])
                except Exception:  # noqa: BLE001
                    pass
                await self.session.cdp.send("Emulation.setGeolocationOverride", GEO_PRESETS[preset])
            if action.get("reload", True):
                await page.goto(f"{self.session.base_url}{action.get('path', '/')}", wait_until="networkidle", timeout=12000)
                await page.wait_for_timeout(300)

        elif atype == "set_offline":
            offline = bool(action.get("offline", True))
            await self.session.cdp.send(
                "Network.emulateNetworkConditions",
                {
                    "offline": offline,
                    "latency": 0,
                    "downloadThroughput": 0 if offline else -1,
                    "uploadThroughput": 0 if offline else -1,
                },
            )
            if self.session.adb and action.get("toggle_device_wifi", False):
                self.session.adb.set_network(not offline)

        elif atype == "dispatch_alert_released":
            aid = int(action.get("alert_id", 1))
            if action.get("seed_pending_queue", True):
                # 앱이 실제로 쓰는 키(ondongne.pendingTracks.<세션번호>)에 미전송 기록을 심어야 파기 검사가 의미 있다.
                # 앱이 만들 일 없는 임의 키를 심으면 '안 지웠다'는 거짓 양성이 난다.
                sid = self.last_search_session_id
                if sid is None:
                    raise RuntimeError("API 응답에서 수색 세션 번호(/api/searches/{id})를 보지 못해 미전송 큐를 심을 수 없습니다.")
                await page.evaluate(
                    "(k) => sessionStorage.setItem(k, JSON.stringify([{ seq: 1, probe: true }]))",
                    f"ondongne.pendingTracks.{sid}",
                )
            await page.evaluate(
                """(alertId) => {
                  window.dispatchEvent(new CustomEvent('ondongne:alert-released', {
                    detail: { type: 'ALERT_RELEASED', alertId, releasedAt: new Date().toISOString() }
                  }));
                }""",
                aid,
            )
            await page.wait_for_timeout(350)

        elif atype == "stale_alert_list_race":
            # 001 US3 R4-4 늦은 목록 응답 경합 전이
            stale_id = int(action.get("stale_alert_id", 99998))
            marker = f"늦은응답검증{stale_id}"

            async def _detail_404(route: Any) -> None:
                await route.fulfill(
                    status=404,
                    content_type="application/json",
                    body='{"code":"ALERT_NOT_FOUND","message":"종료되었거나 없는 경보입니다."}',
                )

            async def _stale_list(route: Any) -> None:
                if "/api/alerts/" in route.request.url:
                    await route.continue_()
                    return
                item = {
                    "alertId": stale_id,
                    "source": "TEST",
                    "isTest": True,
                    "status": "ACTIVE",
                    "regionName": "역삼동",
                    "lastSeenAddr": marker,
                    "lastSeenLat": 37.5006,
                    "lastSeenLng": 127.0364,
                    "issuedAt": "2026-12-21T14:05:00+09:00",
                    "distanceKm": 0.1,
                    "missingPerson": {"nameMasked": "검○○", "gender": "M", "age": 70, "photoUrl": None},
                    "appearanceTags": ["검정 상의"],
                    "extractStatus": "SUCCESS",
                }
                await route.fulfill(status=200, content_type="application/json", body=json.dumps([item], ensure_ascii=False))

            await page.route(f"**/api/alerts/{stale_id}", _detail_404)
            await page.goto(f"{self.session.base_url}/alerts/{stale_id}", wait_until="networkidle", timeout=10000)
            await page.wait_for_timeout(200)
            await page.route("**/api/alerts*", _stale_list)
            try:
                await self.ax.click({"role": "link", "name_contains": "뒤로"})
            except Exception:  # noqa: BLE001
                await page.goto(f"{self.session.base_url}/", wait_until="networkidle", timeout=10000)
            await page.wait_for_timeout(350)
            await page.unroute("**/api/alerts*")
            await page.unroute(f"**/api/alerts/{stale_id}")

        elif atype == "os_permission":
            allow = bool(action.get("allow", True))
            if self.os_ui:
                self.os_ui.handle_os_permission(allow=allow)
            else:
                await page.evaluate("(deny) => window.__ondProbe && window.__ondProbe.setForceDenyGeo(deny)", not allow)

        else:
            raise ValueError(f"알 수 없는 MBT 액션 타입: {atype}")

    async def _restore_online(self) -> None:
        try:
            await self.session.cdp.send(
                "Network.emulateNetworkConditions",
                {"offline": False, "latency": 0, "downloadThroughput": -1, "uploadThroughput": -1},
            )
        except Exception:  # noqa: BLE001
            pass

    async def _landed_on(self, state_def: dict[str, Any]) -> tuple[bool, str]:
        """지나가는 상태는 전체 검증 대신 URL만 본다. SPA 라우팅이 늦을 수 있어 잠깐 기다린다."""
        url_regex = state_def.get("url_regex")
        page = self.session.page
        deadline = time.time() + 1.6
        while True:
            actual = page.url.replace(self.session.base_url, "").split("?", 1)[0] or "/"
            if not url_regex or re.search(str(url_regex), actual):
                return True, actual
            if time.time() >= deadline:
                return False, actual
            await page.wait_for_timeout(120)

    async def _take_edge(
        self,
        model_id: str,
        edge: Edge,
        states: dict[str, Any],
        *,
        full_verify: bool,
    ) -> tuple[str, list[Finding], bool]:
        """
        전이 하나를 실행하고 (판정, 발견 사항, 도착 상태에 왔는지)를 돌려준다.
          PASS    : 조작 성공 + 도착 상태 검증 통과
          FAIL    : 조작은 됐고 도착 상태에도 왔지만 검증 항목이 어긋남 (그 상태에서 계속 진행 가능)
          ERROR   : 조작 자체가 안 됐거나 엉뚱한 화면에 도착함 (이 전이는 이후 경로 계산에서 뺀다)
          PENDING : FAIL·ERROR지만 전이나 도착 상태의 pending_until 작업이 tasks.md에서 아직 체크 전
        """
        src, ev_name, dst = edge
        tr = states[src]["on"][ev_name]
        status, found, reached, acted = await self._judge_edge(model_id, edge, states, full_verify=full_verify)
        if status in ("FAIL", "ERROR") and full_verify:
            # 전이에 단 표시는 전이 전체가 미완성이라 조작 실패까지 덮는다.
            # 상태에 단 표시는 조작이 된 뒤의 결과만 덮는다. 버튼을 못 찾은 실패를 '구현 전'으로 가리지 않기 위해서다.
            refs = list(tr.get("pending_until") or [])
            if acted:
                refs += list(states[dst].get("pending_until") or [])
            left = unfinished_tasks(refs)
            if left:
                # 명세상 아직 구현 전인 동작. tasks.md에서 체크되는 순간부터 진짜 실패로 바뀐다.
                for f in found:
                    f.severity = "INFO"
                    f.title = f"[구현 전 {', '.join(left)}] {f.title}"
                return "PENDING", found, reached
        return status, found, reached

    async def _judge_edge(
        self,
        model_id: str,
        edge: Edge,
        states: dict[str, Any],
        *,
        full_verify: bool,
    ) -> tuple[str, list[Finding], bool, bool]:
        """(판정, 발견 사항, 도착 상태에 왔는지, 조작이 실행됐는지)"""
        src, ev_name, dst = edge
        tr = states[src]["on"][ev_name]
        action = tr.get("action") or {}
        try:
            await self._execute_action(action)
        except Exception as exc:  # noqa: BLE001
            await self._restore_online()
            evidence = {}
            if type(exc) is LookupError and action.get("type", "ax_click") == "ax_click":
                evidence = {"where": f"states.{src}.on.{ev_name}.action", "state": src,
                            "event": ev_name, "failedQuery": action}
            return "ERROR", [
                Finding(
                    evidence=evidence,
                    id=f"MBT-TRANSITION-FAIL-{src}-{ev_name}",
                    category="MBT",
                    severity=tr.get("severity", "HIGH"),
                    route=src,
                    title=f"[전이 실패] `{src}` --({ev_name})--> `{dst}` 조작 실패",
                    detail=str(exc)[:300],
                    spec_ref=tr.get("spec_ref", f"MBT `{model_id}`"),
                )
            ], False, False

        if action.get("restore_online_after"):
            await self._restore_online()

        if full_verify:
            st_findings = await self._verify_state(model_id, dst, states[dst])
            if any(f.id.startswith("MBT-URL-") for f in st_findings):
                return "ERROR", st_findings, False, True
            real = [f for f in st_findings if not f.id.startswith("MBT-PENDING-")]
            if real:
                return "FAIL", st_findings, True, True
            return ("PENDING" if st_findings else "PASS"), st_findings, True, True

        ok, actual = await self._landed_on(states[dst])
        if ok:
            return "PASS", [], True, True
        return "ERROR", [
            Finding(
                id=f"MBT-ROUTE-DRIFT-{src}-{ev_name}",
                category="MBT",
                severity="MEDIUM",
                route=actual,
                title=f"[불안정 전이] 앞서 통과한 `{src}` --({ev_name})--> `{dst}`가 다시 지날 때는 `{actual}`에 도착함",
                detail="같은 조작이 실행마다 다른 화면으로 이어집니다. 타이밍이나 이전 상태에 따라 결과가 갈리는지 확인하세요.",
                spec_ref=tr.get("spec_ref", f"MBT `{model_id}`"),
            )
        ], False, True

    async def run_model(self, model: dict[str, Any]) -> tuple[list[Finding], dict[str, Any], str]:
        """
        전이를 미리 한 줄로 이어 두지 않고, 매번 '아직 안 본 전이 중 지금 위치에서 가장 가까운 것'을 고른다.
        조작이 안 된 전이(ERROR)는 이후 경로 계산에서 빼므로, 실패 하나가 그 뒤 전이를 통째로 가리지 않는다.
        실패한 전이를 거치지 않고는 닿을 수 없는 전이만 BLOCKED로 남는다.
        """
        model_id = str(model.get("id", "mbt-model"))
        states: dict[str, Any] = model["states"]
        initial = str(model["initial"])
        edges = model_edges(model)
        self.vitals_samples = []
        self.recorder.clear()
        self._failures = []
        self._replays = []
        self._diagnostic_errors = []

        from .live_hub import LIVE_HUB

        if LIVE_HUB.enabled:
            LIVE_HUB.emit(
                "model_init",
                {
                    "modelId": model_id,
                    "title": str(model.get("title", model_id)),
                    "initial": initial,
                    "states": [
                        {
                            "id": s_name,
                            "description": str(s_def.get("description", "")),
                            "specRef": str(s_def.get("spec_ref", "")),
                        }
                        for s_name, s_def in states.items()
                    ],
                    "edges": [
                        {
                            "id": f"{s}::{ev}::{d}",
                            "from": s,
                            "event": ev,
                            "to": d,
                            "specRef": str((states[s].get("on") or {}).get(ev, {}).get("spec_ref", "")),
                        }
                        for (s, ev, d) in edges
                    ],
                },
            )
            LIVE_HUB.log("MODEL", f"선언형 상태 머신 로드: {model_id} (상태 {len(states)}개, 전이 {len(edges)}개)")

        findings: list[Finding] = lint_model(model)
        results: dict[Edge, str] = {}
        broken: set[Edge] = set()
        verified_states: set[str] = set()
        resets = 0
        cur: str | None = None  # None = 지금 어느 상태인지 모름 → 초기화 필요

        def on_resp(resp: Any) -> None:
            if "/api/" in resp.url:
                path_only = resp.url.replace(self.session.base_url, "").split("?", 1)[0]
                self.recent_api_headers[path_only] = {k.lower(): v for k, v in resp.headers.items()}
                self.recent_api_statuses[path_only] = resp.status
                m = re.match(r"^/api/searches/(\d+)(?:/|$)", path_only)
                if m and resp.status < 400:
                    self.last_search_session_id = int(m.group(1))

        self.session.page.on("response", on_resp)
        try:
            while True:
                pending = [e for e in edges if e not in results]
                if not pending:
                    break

                choice: tuple[str, list[Edge], Edge] | None = None
                starts = ([cur] if cur is not None else []) + ([initial] if cur != initial else [])
                for start in starts:
                    for e in pending:
                        route = shortest_route(edges, start, e[0], broken)
                        if route is not None and (choice is None or len(route) < len(choice[1])):
                            choice = (start, route, e)
                    if choice:
                        break
                if choice is None:
                    for e in pending:
                        results[e] = "BLOCKED"
                    break

                start, prefix, target = choice
                if start != cur:
                    await self._restore_online()
                    await self._reset_to_initial(model)
                    resets += 1
                    cur = initial
                    if LIVE_HUB.enabled:
                        LIVE_HUB.emit("state_update", {"state": initial, "status": "active"})
                        LIVE_HUB.log("RESET", f"초기 상태 `{initial}` 진입 (reset #{resets})")
                    if initial not in verified_states:
                        init_findings = await self._verify_state(model_id, initial, states[initial])
                        findings.extend(init_findings)
                        await self._record_failure(model_id, initial, init_findings)
                        verified_states.add(initial)
                        if LIVE_HUB.enabled:
                            LIVE_HUB.emit(
                                "state_update",
                                {"state": initial, "status": "failed" if init_findings else "verified"},
                            )
                            await LIVE_HUB.pace(0.7)
                        if any(f.id.startswith("MBT-URL-") for f in init_findings):
                            # 시작 화면부터 엉뚱하면 어떤 전이도 믿을 수 없다
                            for e in pending:
                                results[e] = "BLOCKED"
                            break

                for step in prefix + [target]:
                    is_target = step == target
                    edge_id = f"{step[0]}::{step[1]}::{step[2]}"
                    if LIVE_HUB.enabled:
                        LIVE_HUB.emit(
                            "edge_active",
                            {
                                "id": edge_id,
                                "from": step[0],
                                "event": step[1],
                                "to": step[2],
                                "fullVerify": is_target,
                            },
                        )
                        if is_target:
                            LIVE_HUB.log("TRANSITION", f"{step[0]} --({step[1]})--> {step[2]}")
                    try:
                        await self.recorder.capture_step_frame(self.session, edge_id)
                    except Exception as exc:
                        self._diagnostic_errors.append(f"Frame: {type(exc).__name__}")
                    status, step_findings, reached = await self._take_edge(
                        model_id, step, states, full_verify=is_target
                    )
                    findings.extend(step_findings)
                    if status in ("FAIL", "ERROR"):
                        await self._record_failure(model_id, edge_id, step_findings)
                    if is_target:
                        results[step] = status
                        if reached:
                            verified_states.add(step[2])
                        if LIVE_HUB.enabled:
                            LIVE_HUB.emit(
                                "edge_result",
                                {"id": edge_id, "from": step[0], "event": step[1], "to": step[2], "result": status},
                            )
                            LIVE_HUB.emit(
                                "state_update",
                                {
                                    "state": step[2],
                                    "status": "verified" if status in ("PASS", "PENDING") else "failed",
                                },
                            )
                            passed_so_far = sum(1 for v in results.values() if v == "PASS")
                            failed_so_far = sum(1 for v in results.values() if v in ("FAIL", "ERROR"))
                            LIVE_HUB.emit(
                                "status",
                                {
                                    "passed": passed_so_far,
                                    "failed": failed_so_far,
                                    "total": len(edges),
                                },
                            )
                            LIVE_HUB.log(
                                "RESULT",
                                f"[{status}] {step[0]} --({step[1]})--> {step[2]}",
                                level="pass" if status == "PASS" else ("warn" if status == "PENDING" else "fail"),
                            )
                            await LIVE_HUB.pace(1.0)
                    elif not reached:
                        results[step] = "FLAKY"
                        if LIVE_HUB.enabled:
                            LIVE_HUB.emit(
                                "edge_result",
                                {"id": edge_id, "from": step[0], "event": step[1], "to": step[2], "result": "FLAKY"},
                            )
                    else:
                        if LIVE_HUB.enabled:
                            LIVE_HUB.emit("state_update", {"state": step[2], "status": "active"})
                            await LIVE_HUB.pace(0.35)
                    if not reached:
                        # 어디에 있는지 모르니 이 전이는 경로 계산에서 빼고 다음엔 처음부터 다시 간다
                        broken.add(step)
                        cur = None
                        break
                    cur = step[2]
        finally:
            self.session.page.remove_listener("response", on_resp)
            await self._clear_custom_routes()
            await self._restore_online()

        # BLOCKED 전이마다 어떤 실패 때문에 못 갔는지 남긴다
        blocked = [e for e, r in results.items() if r == "BLOCKED"]
        if blocked:
            findings.append(
                Finding(
                    id=f"MBT-COVERAGE-BLOCKED-{model_id}",
                    category="MBT",
                    severity="LOW",
                    route="-",
                    title=f"전이 {len(blocked)}개는 앞선 실패 때문에 검증하지 못함",
                    detail=(
                        "못 본 전이: "
                        + ", ".join(f"{s}--({ev})-->{d}" for s, ev, d in blocked)
                        + " / 막은 실패: "
                        + ", ".join(f"{s}--({ev})-->{d}" for s, ev, d in sorted(broken))
                    ),
                    spec_ref=f"MBT `{model_id}`",
                    suggestion="막은 실패부터 고치면 다음 실행에서 이 전이들도 검증됩니다.",
                )
            )

        mermaid = self._render_state_diagram(initial, states, results)
        counts = {
            k: sum(1 for v in results.values() if v == k)
            for k in ("PASS", "FAIL", "PENDING", "ERROR", "FLAKY", "BLOCKED")
        }
        vitals_summary = {
            "samples": len(self.vitals_samples),
            "maxCls": max((s["cls"] for s in self.vitals_samples), default=0.0),
            "maxLcpMs": max((s["lcpMs"] for s in self.vitals_samples), default=0),
            "maxInpMs": max((s["inpMs"] for s in self.vitals_samples), default=0),
            "maxTbtMs": max((s["tbtMs"] for s in self.vitals_samples), default=0),
            "peakJsHeapMb": max((s["jsHeapMb"] for s in self.vitals_samples), default=0.0),
            "peakDomNodes": max((s["domNodes"] for s in self.vitals_samples), default=0),
            "maxOverflowPx": max((s["overflowPx"] for s in self.vitals_samples), default=0.0),
        }
        healing = None
        if self._failures:
            try:
                healing = await asyncio.to_thread(SelfHealingAnalyzer().save_review_copy, model, self._failures)
                if LIVE_HUB.enabled:
                    LIVE_HUB.emit("healing", healing)
            except Exception as exc:
                self._diagnostic_errors.append(f"Healing: {type(exc).__name__}")
        metrics = {
            "mbt_model": {
                "replays": self._replays,
                "healing": healing,
                "diagnosticErrors": self._diagnostic_errors,
                "modelId": model_id,
                "title": model.get("title", ""),
                "totalStates": len(states),
                "verifiedStates": len(verified_states),
                "totalTransitions": len(edges),
                "passedTransitions": counts["PASS"],
                "resultCounts": counts,
                "resets": resets,
                "invisibleVitals": vitals_summary,
                "transitions": [
                    {"from": s, "event": e, "to": d, "result": results.get((s, e, d), "BLOCKED")}
                    for (s, e, d) in edges
                ],
            }
        }
        return findings, metrics, mermaid

    @staticmethod
    def _render_state_diagram(
        initial: str,
        states: dict[str, Any],
        edge_results: dict[tuple[str, str, str], str],
    ) -> str:
        lines = ["stateDiagram-v2", f"  [*] --> {initial}"]
        for s_name, s_def in states.items():
            desc = str(s_def.get("description", "")).replace('"', "'")
            if desc:
                lines.append(f'  state "{s_name} ({desc})" as {s_name}')
        for (src, ev, dst), res in edge_results.items():
            mark = "OK" if res == "PASS" else res
            lines.append(f"  {src} --> {dst}: {ev} [{mark}]")
        return "\n".join(lines)
