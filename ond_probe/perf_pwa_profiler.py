from __future__ import annotations

import json
from typing import Any
import urllib.parse

from .config import Finding
from .live_hub import LIVE_HUB
from .session import ActiveSession
from .vitals_sensor import sample_invisible_vitals

PERF_ROUTES = [
    ("/", "홈 (KakaoMap + 경보 카드)"),
    ("/alerts/1", "실종자 상세 (Three.js Figure3D)"),
    ("/alerts/1/searching", "수색 진행 화면"),
    ("/my", "마이 화면"),
]


async def _get_js_heap_mb(session: ActiveSession) -> float | None:
    try:
        res = await session.cdp.send("Performance.getMetrics")
        for m in res.get("metrics", []):
            if m.get("name") == "JSHeapUsedSize":
                return round(float(m["value"]) / (1024 * 1024), 2)
    except Exception:  # noqa: BLE001
        pass
    return None


async def run_perf_pwa_audit(
    session: ActiveSession,
    *,
    cpu_throttle_rate: int = 4,
) -> tuple[list[Finding], dict[str, Any]]:
    """
    모바일 4x CPU 스로틀링 + Fast 4G 조건에서 화면별 LCP·CLS·LongTask,
    Three.js Figure3D 유휴 렌더링 루프 및 반복 진입 메모리 누수,
    PWA Manifest·아이콘·Workbox Service Worker `/api/` 간섭을 진단한다.
    """
    findings: list[Finding] = []
    page = session.page
    perf_rows: list[dict[str, Any]] = []

    if LIVE_HUB.enabled:
        LIVE_HUB.emit(
            "model_init",
            {
                "modelId": "ondongne-perf-cls-memory-audit",
                "title": f"모바일 {cpu_throttle_rate}x CPU 감속 Core Web Vitals(LCP/CLS/TBT) + Three.js 30fps 상한/메모리 누수 심층 감사",
                "initial": "cpu_throttle_ready",
                "states": [
                    {"id": "cpu_throttle_ready", "description": f"모바일 {cpu_throttle_rate}x CPU 스로틀링 활성화", "specRef": "CDP CPU Throttling"},
                    {"id": "route_home_vitals", "description": "홈(/) LCP, CLS, TBT, Layout 계측", "specRef": "Core Web Vitals"},
                    {"id": "route_detail_3d_fps", "description": "상세(/alerts/1) 3D 30fps 상한 & GPU 계측", "specRef": "006 FR-013, FR-023"},
                    {"id": "route_searching_vitals", "description": "수색(/searching) 렌더링 & CLS 계측", "specRef": "002 Searching Perf"},
                    {"id": "route_my_vitals", "description": "마이(/my) LCP, CLS, Heap 계측", "specRef": "002 My Perf"},
                    {"id": "webgl_leak_5cycles", "description": "홈 <-> 3D 상세 5회 왕복 JS Heap/Canvas 누수", "specRef": "006 R3-3, R6-5"},
                    {"id": "pwa_workbox_audit", "description": "PWA 매니페스트 & SW /api/* 가로채기 점검", "specRef": "002 FR-026"},
                ],
                "edges": [
                    {"id": "cpu_throttle_ready::PROFILE_HOME::route_home_vitals", "from": "cpu_throttle_ready", "event": "PROFILE_HOME", "to": "route_home_vitals"},
                    {"id": "route_home_vitals::PROFILE_DETAIL_3D::route_detail_3d_fps", "from": "route_home_vitals", "event": "PROFILE_DETAIL_3D", "to": "route_detail_3d_fps"},
                    {"id": "route_detail_3d_fps::PROFILE_SEARCHING::route_searching_vitals", "from": "route_detail_3d_fps", "event": "PROFILE_SEARCHING", "to": "route_searching_vitals"},
                    {"id": "route_searching_vitals::PROFILE_MY::route_my_vitals", "from": "route_searching_vitals", "event": "PROFILE_MY", "to": "route_my_vitals"},
                    {"id": "route_my_vitals::STRESS_3D_5X_CYCLES::webgl_leak_5cycles", "from": "route_my_vitals", "event": "STRESS_3D_5X_CYCLES", "to": "webgl_leak_5cycles"},
                    {"id": "webgl_leak_5cycles::AUDIT_PWA_SW::pwa_workbox_audit", "from": "webgl_leak_5cycles", "event": "AUDIT_PWA_SW", "to": "pwa_workbox_audit"},
                ],
            },
        )
        LIVE_HUB.emit("state_update", {"state": "cpu_throttle_ready", "status": "verified"})
        LIVE_HUB.emit("status", {"passed": 0, "failed": 0, "total": 6})

    # 1) 모바일 CPU/네트워크 스로틀링 적용 (에뮬레이션 기본, 실기기에서도 CDP 지원 범위 내 동작)
    if session.target == "emulate" and cpu_throttle_rate > 1:
        try:
            await session.cdp.send("Emulation.setCPUThrottlingRate", {"rate": cpu_throttle_rate})
        except Exception:  # noqa: BLE001
            pass

    perf_edge_meta = [
        ("cpu_throttle_ready::PROFILE_HOME::route_home_vitals", "cpu_throttle_ready", "PROFILE_HOME", "route_home_vitals"),
        ("route_home_vitals::PROFILE_DETAIL_3D::route_detail_3d_fps", "route_home_vitals", "PROFILE_DETAIL_3D", "route_detail_3d_fps"),
        ("route_detail_3d_fps::PROFILE_SEARCHING::route_searching_vitals", "route_detail_3d_fps", "PROFILE_SEARCHING", "route_searching_vitals"),
        ("route_searching_vitals::PROFILE_MY::route_my_vitals", "route_searching_vitals", "PROFILE_MY", "route_my_vitals"),
    ]
    passed_stages = 0

    try:
        for idx_r, (route_path, label) in enumerate(PERF_ROUTES):
            e_id, e_from, e_ev, e_to = perf_edge_meta[idx_r]
            if LIVE_HUB.enabled:
                LIVE_HUB.emit("edge_active", {"id": e_id, "from": e_from, "event": e_ev, "to": e_to})
                LIVE_HUB.log("PERF-SCAN", f"[{cpu_throttle_rate}x CPU] `{route_path}` ({label}) 계측 중...")

            full_url = f"{session.base_url}{route_path}"
            await page.goto("about:blank")
            await page.goto(full_url, wait_until="networkidle", timeout=15000)
            await page.wait_for_timeout(550)

            snap = await page.evaluate("() => window.__ondProbe ? window.__ondProbe.getSnapshot() : {}")
            heap_mb = await _get_js_heap_mb(session)

            idle_raf: int | str = "-"
            if route_path == "/alerts/1":
                # 006 명세: 걷는 마네킹은 30fps 상한으로 제한(FR-013, SC-014)되며, 60fps 이상 무제한 루프는 발열 위반이다
                await page.evaluate("() => window.__ondProbe && window.__ondProbe.startRafCount()")
                await page.wait_for_timeout(1000)
                idle_raf = int(
                    await page.evaluate("() => window.__ondProbe ? window.__ondProbe.stopRafCount() : 0")
                )

                if isinstance(idle_raf, int) and idle_raf > 45:
                    findings.append(
                        Finding(
                            id="PERF-THREE-FPS-CAP-EXCEEDED",
                            category="PERF",
                            severity="MEDIUM",
                            route="/alerts/1",
                            title=f"Three.js `Figure3D` 렌더링 루프가 30fps 상한을 초과해 초당 {idle_raf}회 호출됨",
                            detail="모바일 발열 및 배터리 절약을 위한 30fps 프레임 상한(006 FR-013)을 초과했습니다.",
                            evidence={"rafPerSec": idle_raf},
                            spec_ref="006 FR-013 & SC-014 (모바일 30fps 상한)",
                            suggestion="30fps 프레임 스텝 제한과 화면 이탈 시 `IntersectionObserver` 일시정지를 확인하세요.",
                        )
                    )

            lcp_ms = int(snap.get("lcpMs", 0))
            cls_val = float(snap.get("cls", 0.0))
            long_tasks = int(snap.get("longTaskCount", 0))
            tbt_ms = int(snap.get("totalBlockingTimeMs", 0))
            max_lt = int(snap.get("maxLongTaskMs", 0))

            row = {
                "route": route_path,
                "label": label,
                "lcpMs": lcp_ms,
                "lcpElement": snap.get("lcpElement", ""),
                "cls": cls_val,
                "longTaskCount": long_tasks,
                "tbtMs": tbt_ms,
                "maxLongTaskMs": max_lt,
                "idleRafPerSec": idle_raf,
                "jsHeapMb": heap_mb if heap_mb is not None else "-",
            }
            perf_rows.append(row)

            slug = route_path.strip("/").replace("/", "-") or "home"
            if lcp_ms > 2500:
                findings.append(
                    Finding(
                        id=f"PERF-LCP-SLOW-{slug}",
                        category="PERF",
                        severity="MEDIUM",
                        route=route_path,
                        title=f"모바일 스로틀링 기준 LCP 지연 ({lcp_ms}ms > 2500ms)",
                        detail=f"`{label}` 화면의 최대 콘텐츠 페인트(`{row['lcpElement']}`)가 {lcp_ms}ms 걸렸습니다.",
                        evidence=row,
                        spec_ref="Core Web Vitals (LCP <= 2500ms)",
                        suggestion="초기 번들 청크 분리, 폰트/이미지 preload 및 불필요한 초기 API 직렬 대기를 줄이세요.",
                    )
                )
            if cls_val > 0.1:
                findings.append(
                    Finding(
                        id=f"PERF-CLS-HIGH-{slug}",
                        category="PERF",
                        severity="MEDIUM",
                        route=route_path,
                        title=f"화면 로딩 중 레이아웃 밀림(CLS={cls_val} > 0.1) 감지",
                        detail=f"비동기 데이터·지도·3D 영역이 로드되면서 화면 요소 위치가 흔들려 오터치를 유발할 수 있습니다.",
                        evidence=row,
                        spec_ref="Core Web Vitals (CLS <= 0.1)",
                        suggestion="로딩 전 스켈레톤이나 고정 `min-height`를 부여해 카드/배너 삽입 시 하단 레이아웃 이동을 막으세요.",
                    )
                )
            if tbt_ms > 300 or max_lt > 180:
                findings.append(
                    Finding(
                        id=f"PERF-LONGTASK-{slug}",
                        category="PERF",
                        severity="LOW",
                        route=route_path,
                        title=f"메인 스레드 블로킹 Long Task 감지 (최대 {max_lt}ms, TBT {tbt_ms}ms)",
                        detail=f"`{label}` 진입 중 50ms 초과 작업이 {long_tasks}회 발생했습니다.",
                        evidence=row,
                        spec_ref="모바일 반응성 (INP / TBT)",
                        suggestion="Three.js 초기화나 무거운 연산을 첫 페인트(`requestIdleCallback` / 다음 프레임) 이후로 지연하세요.",
                    )
                )

            if LIVE_HUB.enabled:
                await sample_invisible_vitals(session, label=f"PERF:{route_path}")
                route_ok = lcp_ms <= 2500 and cls_val <= 0.1
                if route_ok:
                    passed_stages += 1
                LIVE_HUB.emit("edge_result", {"id": e_id, "from": e_from, "event": e_ev, "to": e_to, "result": "PASS" if route_ok else "FAIL"})
                LIVE_HUB.emit("state_update", {"state": e_to, "status": "verified" if route_ok else "failed"})
                LIVE_HUB.emit("status", {"passed": passed_stages, "failed": (idx_r + 1) - passed_stages, "total": 6})
                LIVE_HUB.log(
                    "VITALS",
                    f"`{route_path}` LCP={lcp_ms}ms | CLS={cls_val:.4f} | TBT={tbt_ms}ms | Heap={heap_mb}MB | rAF={idle_raf}/s",
                    level="pass" if route_ok else "warn",
                )
                await LIVE_HUB.pace(0.8)
    finally:
        if session.target == "emulate" and cpu_throttle_rate > 1:
            try:
                await session.cdp.send("Emulation.setCPUThrottlingRate", {"rate": 1})
            except Exception:  # noqa: BLE001
                pass

    # 2) 홈 <-> 상세(Three.js Figure3D) 5회 왕복 메모리 & WebGL Canvas 누수 점검
    if LIVE_HUB.enabled:
        LIVE_HUB.emit(
            "edge_active",
            {"id": "route_my_vitals::STRESS_3D_5X_CYCLES::webgl_leak_5cycles", "from": "route_my_vitals", "event": "STRESS_3D_5X_CYCLES", "to": "webgl_leak_5cycles"},
        )
        LIVE_HUB.log("MEM-STRESS", "홈 <-> 3D 마네킹 상세 5회 반복 왕복 WebGL/JS Heap 메모리 누수 측정 시작")

    await page.goto(f"{session.base_url}/", wait_until="domcontentloaded")
    await page.wait_for_timeout(250)
    try:
        await session.cdp.send("HeapProfiler.collectGarbage")
    except Exception:  # noqa: BLE001
        pass
    start_heap = await _get_js_heap_mb(session) or 0.0

    cycles = 5
    for cyc in range(1, cycles + 1):
        await page.goto(f"{session.base_url}/alerts/1", wait_until="domcontentloaded")
        await page.wait_for_timeout(350)
        if LIVE_HUB.enabled:
            await sample_invisible_vitals(session, label=f"3D-Cycle#{cyc}:detail")
        back = page.get_by_role("link", name="뒤로")
        if await back.count() > 0:
            await back.first.click()
            await page.wait_for_timeout(220)
        else:
            await page.goto(f"{session.base_url}/", wait_until="domcontentloaded")
            await page.wait_for_timeout(220)
        if LIVE_HUB.enabled:
            await sample_invisible_vitals(session, label=f"3D-Cycle#{cyc}:home")

    try:
        await session.cdp.send("HeapProfiler.collectGarbage")
    except Exception:  # noqa: BLE001
        pass
    end_heap = await _get_js_heap_mb(session) or 0.0
    delta_heap = round(end_heap - start_heap, 2)
    remaining_canvases = await page.evaluate("() => document.querySelectorAll('canvas').length")

    memory_report = {
        "cycles": cycles,
        "startHeapMb": start_heap,
        "endHeapMb": end_heap,
        "deltaHeapMb": delta_heap,
        "remainingCanvases": remaining_canvases,
    }
    if delta_heap > 12.0:
        findings.append(
            Finding(
                id="PERF-THREE-MEMORY-LEAK",
                category="PERF",
                severity="HIGH",
                route="/alerts/1",
                title=f"상세 화면 {cycles}회 반복 진입 후 JS Heap {delta_heap}MB 누적 증가 (메모리 누수 의심)",
                detail="화면 전환 후에도 해제되지 않은 Three.js 지오메트리, 머티리얼, 이벤트 리스너가 누적되고 있습니다.",
                evidence=memory_report,
                spec_ref="모바일 PWA 장기 실행 안정성",
                suggestion="`onBeforeUnmount`에서 `renderer.forceContextLoss()` 및 모든 Material/Texture/Observer 해제를 확인하세요.",
            )
        )

    if LIVE_HUB.enabled:
        leak_ok = delta_heap <= 12.0 and remaining_canvases == 0
        if leak_ok:
            passed_stages += 1
        LIVE_HUB.emit(
            "edge_result",
            {"id": "route_my_vitals::STRESS_3D_5X_CYCLES::webgl_leak_5cycles", "from": "route_my_vitals", "event": "STRESS_3D_5X_CYCLES", "to": "webgl_leak_5cycles", "result": "PASS" if leak_ok else "FAIL"},
        )
        LIVE_HUB.emit("state_update", {"state": "webgl_leak_5cycles", "status": "verified" if leak_ok else "failed"})
        LIVE_HUB.emit("status", {"passed": passed_stages, "failed": 5 - passed_stages, "total": 6})
        LIVE_HUB.log(
            "MEM-RESULT",
            f"3D 5회 왕복 완료: Heap {start_heap}MB -> {end_heap}MB (증감 {delta_heap:+.2f}MB), 잔여 Canvas={remaining_canvases}개",
            level="pass" if leak_ok else "fail",
        )
        LIVE_HUB.emit(
            "edge_active",
            {"id": "webgl_leak_5cycles::AUDIT_PWA_SW::pwa_workbox_audit", "from": "webgl_leak_5cycles", "event": "AUDIT_PWA_SW", "to": "pwa_workbox_audit"},
        )

    # 3) PWA Manifest · 아이콘 · 테마 컬러 · Workbox Service Worker `/api/` 캐시 간섭 점검
    await page.goto(f"{session.base_url}/", wait_until="networkidle", timeout=12000)
    pwa_info = await page.evaluate(
        r"""async () => {
          const manifestLink = document.querySelector('link[rel="manifest"]');
          const appleTouch = document.querySelector('link[rel="apple-touch-icon"]');
          const themeMeta = document.querySelector('meta[name="theme-color"]');
          let manifest = null;
          let manifestStatus = 0;
          if (manifestLink && manifestLink.href) {
            try {
              const r = await fetch(manifestLink.href);
              manifestStatus = r.status;
              if (r.ok) manifest = await r.json();
            } catch {}
          }
          let swCount = 0;
          let swUrls = [];
          if ('serviceWorker' in navigator) {
            try {
              const regs = await navigator.serviceWorker.getRegistrations();
              swCount = regs.length;
              swUrls = regs.map(r => r.active?.scriptURL || r.installing?.scriptURL || '').filter(Boolean);
            } catch {}
          }
          // /api/* 요청이 SW navigateFallback에 가로채여 SPA HTML로 응답되는지 검사
          let apiFallbackHijacked = false;
          try {
            const probeRes = await fetch('/api/__ond_probe_404_check__', {
              headers: { Accept: 'text/html' },
            });
            const ct = probeRes.headers.get('content-type') || '';
            if (probeRes.status === 200 && ct.includes('text/html')) {
              const body = await probeRes.text();
              if (body.includes('<div id="app"') || body.includes('vite')) {
                apiFallbackHijacked = true;
              }
            }
          } catch {}

          return {
            hasManifestLink: Boolean(manifestLink),
            manifestHref: manifestLink?.getAttribute('href') || '',
            manifestStatus,
            manifest,
            hasAppleTouchIcon: Boolean(appleTouch),
            metaThemeColor: themeMeta?.getAttribute('content') || '',
            swRegistrations: swCount,
            swUrls,
            apiFallbackHijacked,
          };
        }"""
    )

    manifest = pwa_info.get("manifest") or {}
    icons = manifest.get("icons") or []
    theme_color = str(manifest.get("theme_color") or "").lower()

    if not pwa_info["hasManifestLink"] or not manifest:
        findings.append(
            Finding(
                id="PWA-MANIFEST-MISSING",
                category="PWA",
                severity="MEDIUM",
                route="/",
                title="웹 앱 매니페스트(`manifest.webmanifest`)가 로드되지 않음",
                detail=(
                    "개발 서버(`vite dev`)에서는 `vite-plugin-pwa` `devOptions.enabled`가 꺼져 있으면 매니페스트가 노출되지 않을 수 있습니다. "
                    "`--preview` 프로덕션 빌드에서도 동일하면 PWA 설치가 불가능합니다."
                ),
                evidence={"hasManifestLink": pwa_info["hasManifestLink"], "status": pwa_info["manifestStatus"]},
                spec_ref="002 FR-026 & contracts/frontend-common.md 6절",
                suggestion="`python probe.py perf --preview`로 프로덕션 빌드 매니페스트와 Service Worker를 함께 검증하세요.",
            )
        )
    else:
        sizes = {str(ic.get("sizes", "")) for ic in icons}
        has_maskable = any("maskable" in str(ic.get("purpose", "")) for ic in icons)
        if not ("192x192" in sizes and "512x512" in sizes) or not has_maskable:
            findings.append(
                Finding(
                    id="PWA-ICONS-INCOMPLETE",
                    category="PWA",
                    severity="HIGH",
                    route="/",
                    title="PWA 설치 아이콘(`192x192`, `512x512`, `maskable`) 구성 누락",
                    detail=f"매니페스트 `icons`에 등록된 크기=`{sorted(sizes)}`, `maskable` 포함 여부=`{has_maskable}`입니다.",
                    evidence={"icons": icons, "hasAppleTouchIcon": pwa_info["hasAppleTouchIcon"]},
                    spec_ref="002 FR-026 & contracts/frontend-common.md 6절",
                    suggestion="`public/pwa-192x192.png`, `pwa-512x512.png`, `pwa-maskable-512x512.png`, `apple-touch-icon.png`를 생성하고 `vite.config.js`에 등록하세요.",
                )
            )
        if theme_color and theme_color != "#1e3a8a":
            findings.append(
                Finding(
                    id="PWA-THEME-COLOR-DRIFT",
                    category="PWA",
                    severity="LOW",
                    route="/",
                    title=f"PWA `theme_color`(`{theme_color}`)가 확정 브랜드 딥 네이비(`#1E3A8A`)와 다름",
                    detail="옛 프로토타입 주황색(`#ff5a1f`)이 매니페스트에 남아 있습니다.",
                    evidence={"actual": theme_color, "expected": "#1e3a8a"},
                    spec_ref="02_design/brand-mascot.md & 002 FR-026",
                    suggestion="`vite.config.js` manifest의 `theme_color: '#1E3A8A'`, `background_color: '#F6F8FB'`로 갱신하세요.",
                )
            )

    if not pwa_info["hasAppleTouchIcon"]:
        findings.append(
            Finding(
                id="PWA-APPLE-ICON-MISSING",
                category="PWA",
                severity="LOW",
                route="/",
                title="iOS 홈 화면 추가용 `<link rel=\"apple-touch-icon\">` 누락",
                detail="`index.html`에 `apple-touch-icon` 링크가 없어 iOS Safari 홈 화면 추가 시 기본 캡처 아이콘으로 표시됩니다.",
                spec_ref="002 contracts/frontend-common.md 6절",
                suggestion="`index.html` `<head>`에 `<link rel=\"apple-touch-icon\" href=\"/apple-touch-icon.png\" />` 및 `<meta name=\"theme-color\" content=\"#1E3A8A\" />`를 추가하세요.",
            )
        )

    if pwa_info["apiFallbackHijacked"]:
        findings.append(
            Finding(
                id="PWA-SW-API-HIJACK",
                category="PWA",
                severity="CRITICAL",
                route="/api/*",
                title="`/api/*` 요청이 SPA `index.html`로 폴백 가로채기됨 (Workbox `navigateFallbackDenylist` 누락)",
                detail=(
                    "`/api/__ond_probe_404_check__` 요청에 백엔드 오류/404 대신 프론트엔드 `index.html`(`200 text/html`)이 반환되었습니다. "
                    "카카오 OAuth 리다이렉트나 API 직접 호출이 Service Worker에 가로채여 장애를 일으킵니다."
                ),
                evidence={"swUrls": pwa_info["swUrls"]},
                spec_ref="002 contracts/frontend-common.md 6절 (`workbox.navigateFallbackDenylist: [/^\\/api\\//]`)",
                suggestion="`vite.config.js` `VitePWA({ workbox: { navigateFallbackDenylist: [/^\\/api\\//], runtimeCaching: [] } })`를 설정하세요.",
            )
        )

    if LIVE_HUB.enabled:
        pwa_ok = not pwa_info["apiFallbackHijacked"]
        if pwa_ok:
            passed_stages += 1
        LIVE_HUB.emit(
            "edge_result",
            {"id": "webgl_leak_5cycles::AUDIT_PWA_SW::pwa_workbox_audit", "from": "webgl_leak_5cycles", "event": "AUDIT_PWA_SW", "to": "pwa_workbox_audit", "result": "PASS" if pwa_ok else "FAIL"},
        )
        LIVE_HUB.emit("state_update", {"state": "pwa_workbox_audit", "status": "verified" if pwa_ok else "failed"})
        LIVE_HUB.emit("status", {"passed": passed_stages, "failed": 6 - passed_stages, "total": 6})
        LIVE_HUB.log(
            "PWA-RESULT",
            f"PWA 감사: SW 등록={pwa_info['swRegistrations']}개, /api/* 가로채기={pwa_info['apiFallbackHijacked']}",
            level="pass" if pwa_ok else "fail",
        )

    return findings, {
        "perf_routes": perf_rows,
        "memory_leak": memory_report,
        "pwa_audit": {
            "hasManifest": bool(manifest),
            "themeColor": theme_color,
            "iconCount": len(icons),
            "hasAppleTouchIcon": pwa_info["hasAppleTouchIcon"],
            "swRegistrations": pwa_info["swRegistrations"],
            "apiFallbackHijacked": pwa_info["apiFallbackHijacked"],
        },
    }
