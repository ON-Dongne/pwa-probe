from __future__ import annotations

import json
from typing import Any
import urllib.parse

from .config import Finding
from .session import ActiveSession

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

    # 1) 모바일 CPU/네트워크 스로틀링 적용 (에뮬레이션 기본, 실기기에서도 CDP 지원 범위 내 동작)
    if session.target == "emulate" and cpu_throttle_rate > 1:
        try:
            await session.cdp.send("Emulation.setCPUThrottlingRate", {"rate": cpu_throttle_rate})
        except Exception:  # noqa: BLE001
            pass

    try:
        for route_path, label in PERF_ROUTES:
            full_url = f"{session.base_url}{route_path}"
            await page.goto("about:blank")
            await page.goto(full_url, wait_until="networkidle", timeout=15000)
            await page.wait_for_timeout(500)

            snap = await page.evaluate("() => window.__ondProbe ? window.__ondProbe.getSnapshot() : {}")
            heap_mb = await _get_js_heap_mb(session)

            idle_raf: int | str = "-"
            if route_path == "/alerts/1":
                # Three.js Figure3D: 드래그 시작(pointerdown)으로 autoRotate를 멈춘 뒤에도
                # 정지 화면에서 매 프레임 WebGL render 루프가 계속 도는지 1초간 측정
                stage = page.locator(".figure .stage")
                if await stage.count() > 0:
                    box = await stage.first.bounding_box()
                    if box:
                        await page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                        await page.mouse.down()
                        await page.wait_for_timeout(60)
                        await page.mouse.up()
                        await page.wait_for_timeout(200)
                await page.evaluate("() => window.__ondProbe && window.__ondProbe.startRafCount()")
                await page.wait_for_timeout(1000)
                idle_raf = int(
                    await page.evaluate("() => window.__ondProbe ? window.__ondProbe.stopRafCount() : 0")
                )

                if isinstance(idle_raf, int) and idle_raf >= 30:
                    findings.append(
                        Finding(
                            id="PERF-THREE-IDLE-LOOP",
                            category="PERF",
                            severity="MEDIUM",
                            route="/alerts/1",
                            title=f"Three.js `Figure3D`가 회전 정지 후에도 초당 {idle_raf}회 무한 WebGL 렌더링을 수행함",
                            detail=(
                                "사용자가 모델을 터치해 `autoRotate = false`가 된 뒤에도 `requestAnimationFrame` 루프가 멈추지 않고 "
                                "매 프레임 `renderer.render(scene, camera)`를 호출해 모바일 배터리 소모와 발열을 유발합니다."
                            ),
                            evidence={"idleRafPerSec": idle_raf},
                            spec_ref="모바일 PWA 배터리·발열 최적화 (`Figure3D.vue`)",
                            suggestion=(
                                "`autoRotate` 중일 때만 루프를 돌리고 정지 상태에서는 `OrbitControls`의 `'change'` 이벤트에만 렌더링하거나, "
                                "`IntersectionObserver`로 화면 밖 스크롤 시 루프를 일시정지하세요. 또한 동일 색상 Mesh들의 `MeshStandardMaterial` 인스턴스를 공유하세요."
                            ),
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
    finally:
        if session.target == "emulate" and cpu_throttle_rate > 1:
            try:
                await session.cdp.send("Emulation.setCPUThrottlingRate", {"rate": 1})
            except Exception:  # noqa: BLE001
                pass

    # 2) 홈 <-> 상세(Three.js Figure3D) 5회 왕복 메모리 & WebGL Canvas 누수 점검
    await page.goto(f"{session.base_url}/", wait_until="domcontentloaded")
    await page.wait_for_timeout(200)
    try:
        await session.cdp.send("HeapProfiler.collectGarbage")
    except Exception:  # noqa: BLE001
        pass
    start_heap = await _get_js_heap_mb(session) or 0.0

    cycles = 5
    for _ in range(cycles):
        await page.goto(f"{session.base_url}/alerts/1", wait_until="domcontentloaded")
        await page.wait_for_timeout(250)
        back = page.get_by_role("link", name="← 뒤로")
        if await back.count() > 0:
            await back.first.click()
            await page.wait_for_timeout(180)
        else:
            await page.goto(f"{session.base_url}/", wait_until="domcontentloaded")
            await page.wait_for_timeout(180)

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
                detail="화면 전환 후에도 해제되지 않은 Three.js 지오메트리·머티리얼·이벤트 리스너가 누적되고 있습니다.",
                evidence=memory_report,
                spec_ref="모바일 PWA 장기 실행 안정성",
                suggestion="`onBeforeUnmount`에서 `renderer.forceContextLoss()` 및 모든 Material/Texture/Observer 해제를 확인하세요.",
            )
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
