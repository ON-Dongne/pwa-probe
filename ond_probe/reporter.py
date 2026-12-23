from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from typing import Any

from .config import REPORTS_DIR, SEVERITY_ORDER, Finding, _redact_obj


def save_report(
    *,
    findings: list[Finding],
    metrics: dict[str, Any],
    meta: dict[str, Any],
    mermaid_graph: str = "",
    out_dir: Path = REPORTS_DIR,
) -> tuple[Path, Path]:
    """헌법 III 비식별 규칙을 적용해 Markdown 및 JSON 검증 리포트를 저장한다."""
    out_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    stamp = now.strftime("%Y%m%d-%H%M%S")

    sorted_findings = sorted(
        findings,
        key=lambda f: (SEVERITY_ORDER.get(f.severity, 99), f.category, f.id),
    )

    counts = {sev: 0 for sev in SEVERITY_ORDER}
    for f in sorted_findings:
        counts[f.severity] = counts.get(f.severity, 0) + 1

    payload = {
        "generated_at": now.isoformat(timespec="seconds"),
        "meta": _redact_obj(meta),
        "summary": counts,
        "findings": [f.to_safe_dict() for f in sorted_findings],
        "metrics": _redact_obj(metrics),
    }

    json_latest = out_dir / "latest-report.json"
    md_latest = out_dir / "latest-report.md"
    md_stamped = out_dir / f"report-{stamp}.md"

    json_latest.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    md = _render_markdown(payload, mermaid_graph=mermaid_graph)
    md_latest.write_text(md, encoding="utf-8")
    md_stamped.write_text(md, encoding="utf-8")
    return md_latest, json_latest


def _render_markdown(payload: dict[str, Any], *, mermaid_graph: str = "") -> str:
    meta = payload["meta"]
    summary = payload["summary"]
    findings = payload["findings"]
    metrics = payload["metrics"]

    lines: list[str] = [
        "# ON동네 PWA 버그, 접근성, 성능 자동 진단 리포트",
        "",
        f"- **실행 시각**: `{payload['generated_at']}`",
        f"- **대상 URL**: `{meta.get('base_url', '')}`",
        f"- **실행 모드**: `{meta.get('mode', 'emulate')}` ({meta.get('profile') or meta.get('model') or ''})",
        f"- **헌법 III 비식별 마스킹**: 적용됨 (원좌표, JWT, 인증키 자동 제거)",
        "",
        "## 1. 요약 (Severity Summary)",
        "",
        "| CRITICAL | HIGH | MEDIUM | LOW | INFO | 총계 |",
        "| :---: | :---: | :---: | :---: | :---: | :---: |",
        (
            f"| **{summary.get('CRITICAL', 0)}** | **{summary.get('HIGH', 0)}** | "
            f"**{summary.get('MEDIUM', 0)}** | **{summary.get('LOW', 0)}** | "
            f"{summary.get('INFO', 0)} | **{len(findings)}** |"
        ),
        "",
    ]

    if findings:
        lines.extend(["## 2. 발견된 이슈 및 개선 포인트", ""])
        for f in findings:
            badge = f"[{f['severity']}] [{f['category']}]"
            lines.append(f"### `{f['id']}` {badge} {f['title']}")
            lines.append(f"- **경로**: `{f['route']}`")
            if f.get("spec_ref"):
                lines.append(f"- **관련 기준**: {f['spec_ref']}")
            lines.append(f"- **상세**: {f['detail']}")
            if f.get("suggestion"):
                lines.append(f"- **권장 조치**: {f['suggestion']}")
            if f.get("evidence"):
                ev_str = json.dumps(f["evidence"], ensure_ascii=False)
                lines.append(f"- **증거**: `{ev_str}`")
            lines.append("")
    else:
        lines.extend(["## 2. 발견된 이슈 없음", "", "모든 검사를 통과했습니다.", ""])

    if metrics:
        lines.extend(["## 3. 측정 지표 요약 (Smoke, Performance, PWA, Tracking)", ""])
        if "smoke" in metrics:
            sm = metrics["smoke"]
            lines.extend(
                [
                    f"### Stage 0 스모크 체크 ({sm.get('checkedCount', 0)}개 활성 화면 점검)",
                    "",
                    "| 경로 | 화면 | HTTP | 가로 넘침(px) | 버튼 가려짐 | 런타임 예외 |",
                    "| --- | --- | ---: | ---: | ---: | ---: |",
                ]
            )
            for r in sm.get("checkedRoutes", []):
                lines.append(
                    f"| `{r.get('route')}` | {r.get('label')} | {r.get('status')} | "
                    f"{r.get('overflowPx')} | {r.get('occludedCount')} | {r.get('pageErrors')} |"
                )
            if sm.get("skippedUnimplementedOrRedirected"):
                lines.append("")
                lines.append(
                    "- 자동 스킵(미구현/가드 리다이렉트): "
                    + ", ".join(f"`{s}`" for s in sm["skippedUnimplementedOrRedirected"])
                )
            lines.append("")

        if "perf_routes" in metrics:
            lines.extend(
                [
                    "### 화면별 모바일 성능 (CPU Throttling 기준)",
                    "",
                    "| 경로 | LCP (ms) | CLS | Long Tasks | TBT (ms) | rAF/1s | JS Heap (MB) |",
                    "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
                ]
            )
            for row in metrics["perf_routes"]:
                lines.append(
                    f"| `{row.get('route')}` | {row.get('lcpMs', 0)} | {row.get('cls', 0)} | "
                    f"{row.get('longTaskCount', 0)} | {row.get('tbtMs', 0)} | "
                    f"{row.get('idleRafPerSec', '-')} | {row.get('jsHeapMb', '-')} |"
                )
            lines.append("")

        if "memory_leak" in metrics:
            ml = metrics["memory_leak"]
            lines.extend(
                [
                    "### 상세(Three.js Figure3D) 반복 진입 메모리/WebGL 누수 점검",
                    "",
                    f"- 왕복 횟수: `{ml.get('cycles')}회`",
                    f"- 초기 JS Heap: `{ml.get('startHeapMb')} MB` → 종료 JS Heap: `{ml.get('endHeapMb')} MB` (증가량: `{ml.get('deltaHeapMb')} MB`)",
                    f"- 잔여 Canvas 수: `{ml.get('remainingCanvases')}`",
                    "",
                ]
            )

        if "track_scenarios" in metrics:
            lines.extend(["### 002 수색, 오프라인, 해제 파기 시뮬레이션 결과", ""])
            for k, v in metrics["track_scenarios"].items():
                lines.append(f"- **{k}**: `{json.dumps(v, ensure_ascii=False)}`")
            lines.append("")

        if "mbt_model" in metrics:
            mm = metrics["mbt_model"]
            lines.extend(
                [
                    f"### CAKE식 선언형 접근성 상태 머신(MBT) 결과: `{mm.get('modelId')}`",
                    "",
                    f"- **모델명**: {mm.get('title')}",
                    f"- **상태 검증 커버리지**: `{mm.get('verifiedStates')} / {mm.get('totalStates')}`",
                    f"- **전이(Transition) 통과율**: `{mm.get('passedTransitions')} / {mm.get('totalTransitions')}` (초기화 `{mm.get('resets')}회`)",
                    f"- **판정별 개수**: `{json.dumps(mm.get('resultCounts', {}), ensure_ascii=False)}` "
                    "(FAIL=도착은 했지만 검증 어긋남, PENDING=tasks.md에서 아직 체크 안 된 작업의 동작, ERROR=조작 실패 및 엉뚱한 화면, "
                    "FLAKY=통과했던 전이가 다시 지날 때 어긋남, BLOCKED=앞선 실패 때문에 못 감)",
                    "",
                    "| 출발 상태 | 전이 이벤트 (Pure AXTree / CDP) | 도착 상태 | 판정 |",
                    "| --- | --- | --- | :---: |",
                ]
            )
            for tr in mm.get("transitions", []):
                lines.append(f"| `{tr['from']}` | `{tr['event']}` | `{tr['to']}` | **{tr['result']}** |")
            lines.append("")

        if "mbt_models_all" in metrics:
            lines.extend(
                [
                    "### 전체 명세(001~006) 선언형 접근성 상태 머신(MBT) 통합 요약",
                    "",
                    "| 모델 ID | 제목 | 상태 커버리지 | 전이 통과율 | FAIL | ERROR | BLOCKED |",
                    "| --- | --- | :---: | :---: | ---: | ---: | ---: |",
                ]
            )
            for item in metrics["mbt_models_all"]:
                rc = item.get("resultCounts") or {}
                lines.append(
                    f"| `{item.get('modelId')}` | {item.get('title')} | "
                    f"`{item.get('verifiedStates')}/{item.get('totalStates')}` | "
                    f"**`{item.get('passedTransitions')}/{item.get('totalTransitions')}`** | "
                    f"{rc.get('FAIL', 0)} | {rc.get('ERROR', 0)} | {rc.get('BLOCKED', 0)} |"
                )
            lines.append("")

        diagnostics = list(metrics.get("mbt_models_all", []))
        if "mbt_model" in metrics:
            diagnostics.append(metrics["mbt_model"])
        if "nl_agent" in metrics:
            nl = metrics["nl_agent"]
            diagnostics.append(nl)
            lines.extend([
                "### 자연어 주행", "",
                f"- 목표 `{nl['goal']}`",
                f"- 달성 {nl['milestonesDone']}/{nl['milestonesTotal']} · 자동 {nl['agentSteps']}회 · 사람 {nl['humanSteps']}회",
                f"- 저장 모델 `{nl.get('savedModelPath') or '없음'}`", "",
            ])
            for step in nl["steps"]:
                lines.append(f"- {step['actor']} · `{step['action']}`")
            lines.append("")
        for run in diagnostics:
            healing = run.get("healing")
            if not (run.get("replays") or healing or run.get("diagnosticErrors")):
                continue
            lines.extend([f"### 실패 분석 · `{run['modelId']}`", ""])
            for replay in run.get("replays", []):
                lines.append(
                    f"- `{replay.get('edgeOrStep', 'nl')}` · {replay['frameCount']}프레임 · "
                    f"[리플레이]({replay['htmlRelPath']}) · [GIF]({replay['gifRelPath']})"
                )
            if healing:
                lines.append(
                    f"- [수정 제안 {healing['proposalCount']}건]({healing['mdRelPath']}) · "
                    f"[JSON]({healing['jsonRelPath']})"
                )
                if healing.get("healedRelPath"):
                    lines.append(f"- [검토용 모델]({healing['healedRelPath']}) · {healing['appliedCount']}건 반영, 재실행 전")
            for error in run.get("diagnosticErrors", []):
                lines.append(f"- 진단 자료 생성 오류 · `{error}`")
            lines.append("")

        if "mr001_reproduction" in metrics:
            lines.extend(["### 001 MR 재현 결과 (R1 ~ R4, R6)", ""])
            for k, v in metrics["mr001_reproduction"].items():
                lines.append(f"- **{k}**: `{json.dumps(v, ensure_ascii=False)}`")
            lines.append("")

        if "os_adb_e2e" in metrics:
            oe = metrics["os_adb_e2e"]
            lines.extend(
                [
                    f"### Tier 2 Android OS + Stateless ADB 검증 결과 (`{oe.get('passedScenarios')} / {oe.get('totalScenarios')}` 통과)",
                    "",
                    "| 시나리오 | 판정 | 핵심 증거 요약 |",
                    "| --- | :---: | --- |",
                ]
            )
            for sc_name, sc_val in (oe.get("scenarios") or {}).items():
                st = sc_val.get("status", "FAIL")
                lines.append(
                    f"| `{sc_name}` | **{st}** | `{json.dumps(sc_val, ensure_ascii=False)}` |"
                )
            lines.append("")

    if mermaid_graph:
        lines.extend(
            [
                "## 4. 접근성 트리 기반 상태 전이 탐색 그래프 (Cake식 MBT)",
                "",
                "```mermaid",
                mermaid_graph.strip(),
                "```",
                "",
            ]
        )

    return "\n".join(lines)
