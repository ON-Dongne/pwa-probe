"""
사람 눈으로 놓치기 쉬운 비가시 엔지니어링 지표(Invisible Engineering Signals) 실시간 수집기 (`vitals_sensor.py`).

시나리오(MBT / OS-E2E / Perf / UI)의 매 상태 진입마다 10ms 이내로 다음 6대 심층 지표를 동시 샘플링한다:
  1) Core Web Vitals  : 누적 CLS + 방금 흔들린 실제 DOM 요소(`previousRect` -> `currentRect`), LCP(ms), INP(반응 지연 ms)
  2) Main-Thread Jank : 50ms 초과 Long Task 횟수, TBT(Total Blocking Time ms), 최대 블로킹 시간(ms)
  3) Memory & DOM     : CDP `Performance.getMetrics` 기반 JS Heap(MB), 활성 DOM 노드 수, Layout/RecalcStyle 횟수
  4) WebGL 3D GPU     : `Figure3D` 활성 여부, 모드(`mannequin`/`shapes`), Geometries, Textures, Triangles, Draw Calls
  5) Micro Layout Bug : `360px` 기준 서브픽셀 가로 넘침(`docOverflowPx`), `44x44px` 미달 터치 타깃 좌표, 고정 바 가림(Occlusion)
  6) Security/Privacy : 콘솔 에러, 네트워크 5xx/실패, 헌법 III 원좌표/토큰 노출 건수
"""
from __future__ import annotations

import time
from typing import Any

from .live_hub import LIVE_HUB
from .session import ActiveSession
from .ui_a11y_scanner import DOM_LAYOUT_SCAN_JS


async def sample_invisible_vitals(
    session: ActiveSession,
    *,
    label: str = "",
    emit_live: bool = True,
) -> dict[str, Any]:
    page = session.page
    cdp = session.cdp

    # 1) CDP 엔진 레벨 메트릭 (JSHeapUsedSize, Nodes, LayoutCount, RecalcStyleCount)
    js_heap_mb = 0.0
    dom_nodes = 0
    layout_count = 0
    style_recalc_count = 0
    try:
        m_res = await cdp.send("Performance.getMetrics")
        by_name = {m["name"]: float(m["value"]) for m in (m_res.get("metrics") or []) if "name" in m}
        js_heap_mb = round(by_name.get("JSHeapUsedSize", 0.0) / (1024.0 * 1024.0), 2)
        dom_nodes = int(by_name.get("Nodes", 0))
        layout_count = int(by_name.get("LayoutCount", 0))
        style_recalc_count = int(by_name.get("RecalcStyleCount", 0))
    except Exception:  # noqa: BLE001
        pass

    # 2) 브라우저 PerformanceObserver(CLS + 흔들린 요소 좌표, LCP, INP, LongTask) & Three.js WebGL GPU 메모리
    web_data = await page.evaluate(
        """() => {
          const snap = window.__ondProbe ? window.__ondProbe.getSnapshot() : {};
          const newShifts = window.__ondProbe && window.__ondProbe.drainRecentShifts
            ? window.__ondProbe.drainRecentShifts()
            : [];
          const f3d = window.__figure3d || null;
          const mem = (f3d && f3d.info && f3d.info.memory) ? f3d.info.memory : null;
          const ren = (f3d && f3d.info && f3d.info.render) ? f3d.info.render : null;
          return {
            route: location.pathname || '/',
            vw: window.innerWidth || 360,
            vh: window.innerHeight || 800,
            snap,
            newShifts,
            gpu: f3d ? {
              active: true,
              mode: f3d.mode,
              walking: Boolean(f3d.walking),
              ageGroup: f3d.ageGroup,
              geometries: mem ? mem.geometries : 0,
              textures: mem ? mem.textures : 0,
              triangles: ren ? ren.triangles : 0,
              calls: ren ? ren.calls : 0,
              renders: f3d.renders || 0,
            } : {
              active: false,
              mode: 'none',
              walking: false,
              ageGroup: null,
              geometries: 0,
              textures: 0,
              triangles: 0,
              calls: 0,
              renders: 0,
            },
            canvasCount: document.querySelectorAll('canvas').length,
          };
        }"""
    )

    # 3) 육안으로 놓치기 쉬운 1~2px 가로 넘침, 44px 미달 터치 타깃, 고정 오버레이 가림 스캔
    layout_scan: dict[str, Any] = {
        "docOverflowPx": 0,
        "smallTouchTargets": [],
        "occludedControls": [],
        "overlayCollisions": [],
    }
    try:
        layout_scan = await page.evaluate(DOM_LAYOUT_SCAN_JS)
    except Exception:  # noqa: BLE001
        pass

    snap = web_data.get("snap") or {}
    new_shifts = web_data.get("newShifts") or []
    small_targets = [
        t
        for t in (layout_scan.get("smallTouchTargets") or [])
        # 카카오 지도 SDK 자체 내장 저작권 로고 링크(32x10px)는 서드파티 고정 위젯이므로 앱 컨트롤 검사에서 분리
        if "Kakao 맵으로 이동" not in str(t.get("label", ""))
        and "map.kakao.com" not in str(t.get("label", ""))
    ]
    occluded = layout_scan.get("occludedControls") or []
    collisions = layout_scan.get("overlayCollisions") or []
    overflow_px = float(layout_scan.get("docOverflowPx") or 0.0)

    payload: dict[str, Any] = {
        "ts": round(time.time(), 3),
        "label": label or web_data.get("route", "/"),
        "route": web_data.get("route", "/"),
        "vw": int(web_data.get("vw") or 360),
        "vh": int(web_data.get("vh") or 800),
        "cls": float(snap.get("cls") or 0.0),
        "newShifts": new_shifts,
        "lcpMs": int(snap.get("lcpMs") or 0),
        "lcpElement": str(snap.get("lcpElement") or ""),
        "inpMs": int(snap.get("inpMs") or 0),
        "lastEventMs": int(snap.get("lastEventMs") or 0),
        "longTaskCount": int(snap.get("longTaskCount") or 0),
        "tbtMs": int(snap.get("totalBlockingTimeMs") or 0),
        "maxLongTaskMs": int(snap.get("maxLongTaskMs") or 0),
        "jsHeapMb": js_heap_mb,
        "domNodes": dom_nodes,
        "layoutCount": layout_count,
        "styleRecalcCount": style_recalc_count,
        "gpu": web_data.get("gpu"),
        "canvasCount": int(web_data.get("canvasCount") or 0),
        "overflowPx": overflow_px,
        "smallTargets": small_targets[:6],
        "smallTargetCount": len(small_targets),
        "occludedCount": len(occluded),
        "occluded": occluded[:4],
        "collisionCount": len(collisions),
        "consoleErrors": len(session.telemetry.console_errors),
        "pageErrors": len(session.telemetry.page_errors),
        "privacyLeaks": len([p for p in session.telemetry.privacy_leaks if not p.get("dev_only")]),
    }

    if emit_live and LIVE_HUB.enabled:
        LIVE_HUB.emit("vitals", payload)

        # 육안으로 안 보이는 이상 징후가 포착되면 텔레메트리에 즉시 경고 카드로 기록
        for sh in new_shifts:
            val = float(sh.get("value") or 0.0)
            if val >= 0.005:
                srcs = sh.get("sources") or []
                first_sel = srcs[0].get("selector", "element") if srcs else "element"
                prev_r = srcs[0].get("prev") if srcs else None
                curr_r = srcs[0].get("curr") if srcs else None
                move_desc = ""
                if prev_r and curr_r:
                    move_desc = f"({prev_r['x']},{prev_r['y']}) -> ({curr_r['x']},{curr_r['y']})"
                LIVE_HUB.log(
                    "CLS-SHIFT",
                    f"미세 레이아웃 밀림 감지: +{val:.4f} (누적 CLS={payload['cls']:.4f}) on `{first_sel}`",
                    level="warn" if payload["cls"] <= 0.1 else "fail",
                    detail=f"route={payload['route']} {move_desc}".strip(),
                )

        if overflow_px > 1.0 and not str(payload["route"]).startswith("/admin"):
            LIVE_HUB.log(
                "OVERFLOW",
                f"360px 뷰포트 가로 넘침 감지: +{overflow_px}px",
                level="fail",
                detail=f"route={payload['route']}",
            )

        if small_targets and not str(payload["route"]).startswith("/admin"):
            sample_t = small_targets[0]
            LIVE_HUB.log(
                "TOUCH-44PX",
                f"44x44px 미달 터치 타깃 {len(small_targets)}개 감지: `{sample_t.get('label') or sample_t.get('selector')}` ({sample_t.get('width')}x{sample_t.get('height')}px)",
                level="warn",
                detail=f"route={payload['route']}",
            )

        if occluded:
            LIVE_HUB.log(
                "OCCLUSION",
                f"고정 바/시트에 가려진 컨트롤 {len(occluded)}건 감지",
                level="fail",
                detail=f"route={payload['route']}",
            )

    return payload
