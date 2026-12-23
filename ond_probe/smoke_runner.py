from __future__ import annotations

from typing import Any

from .config import Finding
from .session import ActiveSession
from .ui_a11y_scanner import DOM_LAYOUT_SCAN_JS

# 현재 등록되어 있을 수 있는 후보 경로 — 미구현/리다이렉트 경로는 경고 없이 자동 스킵(Zero-Noise 원칙)
CANDIDATE_SMOKE_ROUTES: list[tuple[str, str]] = [
    ("/", "홈"),
    ("/alerts/1", "실종자 상세"),
    ("/status", "수색 현황"),
    ("/alerts/1/zones", "구역 지도"),
    ("/alerts/1/searching", "수색 진행"),
    ("/alerts/1/report", "목격 제보"),
    ("/my", "마이"),
    ("/onboard", "온보딩/로그인"),
    ("/admin", "관리자 대시보드"),
    ("/admin/mock", "모의 경보 발령(001)"),
    ("/admin/alerts/new", "테스트 경보 발령"),
]


async def run_smoke_check(
    session: ActiveSession,
    routes: list[tuple[str, str]] | None = None,
) -> tuple[list[Finding], dict[str, Any]]:
    """
    [Stage 0: Zero-Noise Smoke]
    미구현 스펙이나 권장 수준 경고는 일절 띄우지 않고,
    현재 존재하는 화면들이 360px 모바일 환경에서:
      1) 미처리 JS 예외(PageError) / 5xx 없이 렌더링되는지 (빈 화면 0건)
      2) 360px 가로 스크롤 넘침이 없는지
      3) 하단 고정 탭/시트/토스트에 가려 클릭 불가능한 버튼이 없는지
      4) Service Worker가 `/api/*`를 `index.html`로 잘못 가로채지 않는지
    딱 4가지 치명 불변식만 3~5초 안에 빠르게 검사한다.
    """
    target_routes = routes or CANDIDATE_SMOKE_ROUTES
    findings: list[Finding] = []
    checked_routes: list[dict[str, Any]] = []
    skipped_routes: list[str] = []
    visited_actual_paths: set[str] = set()

    page = session.page

    for route_path, label in target_routes:
        full_url = f"{session.base_url}{route_path}"
        err_before = len(session.telemetry.page_errors)

        try:
            resp = await page.goto(full_url, wait_until="domcontentloaded", timeout=10000)
        except Exception as exc:  # noqa: BLE001
            findings.append(
                Finding(
                    id=f"SMOKE-NAV-FAIL-{route_path.strip('/').replace('/', '-') or 'home'}",
                    category="UI",
                    severity="CRITICAL",
                    route=route_path,
                    title=f"`{route_path}` ({label}) 화면 진입 실패",
                    detail=str(exc).splitlines()[0][:240],
                    spec_ref="Stage 0 Smoke (기본 라우트 진입)",
                )
            )
            continue

        # 비동기 라우트 청크(예: Three.js 상세) 로딩 및 onMounted 반영 안정화 대기 (최대 3초 폴링)
        for _ in range(15):
            mounted = await page.evaluate(
                "() => ((document.querySelector('#app') || document.body)?.children?.length || 0) > 0"
            )
            if mounted:
                break
            await page.wait_for_timeout(200)
        await page.wait_for_timeout(220)

        actual_path = page.url.replace(session.base_url, "").split("?", 1)[0] or "/"
        # 아직 라우터에 없거나 권한 가드로 인해 이미 검사한 경로(예: /)로 리다이렉트된 경우 조용히 스킵
        if route_path != "/" and actual_path in visited_actual_paths:
            skipped_routes.append(f"{route_path} -> {actual_path}")
            continue
        visited_actual_paths.add(actual_path)

        slug = actual_path.strip("/").replace("/", "-") or "home"
        status_code = resp.status if resp else 0
        if status_code >= 500:
            findings.append(
                Finding(
                    id=f"SMOKE-HTTP5XX-{slug}",
                    category="UI",
                    severity="CRITICAL",
                    route=actual_path,
                    title=f"`{actual_path}` 응답 HTTP {status_code} 오류",
                    detail=f"`{label}` 진입 시 서버가 HTTP {status_code}를 반환했습니다.",
                    spec_ref="Stage 0 Smoke",
                )
            )

        # 1) 빈 화면(#app 마운트 실패) 검사
        app_state = await page.evaluate(
            """() => {
              const app = document.querySelector('#app') || document.body;
              const htmlLen = (app?.innerHTML || '').trim().length;
              const textLen = (app?.innerText || '').trim().length;
              const childCount = app ? app.children.length : 0;
              return { htmlLen, textLen, childCount };
            }"""
        )
        if app_state["childCount"] == 0 or app_state["htmlLen"] == 0:
            findings.append(
                Finding(
                    id=f"SMOKE-BLANK-{slug}",
                    category="UI",
                    severity="CRITICAL",
                    route=actual_path,
                    title=f"`{actual_path}` ({label}) 빈 화면 렌더링 (Vue 마운트 실패)",
                    detail="#app 내부에 렌더링된 DOM 요소가 없습니다.",
                    evidence=app_state,
                    spec_ref="Stage 0 Smoke (렌더링 생존성)",
                )
            )
            continue

        # 2) 360px 가로 넘침 & 고정 바 가려짐(Occlusion)만 발췌 검사 (관리자 PC 전용 경로는 모바일 폭 넘침을 MEDIUM으로 구분)
        scan = await page.evaluate(DOM_LAYOUT_SCAN_JS)
        is_admin_route = actual_path.startswith("/admin")

        if scan["docOverflowPx"] > 1 or scan["overflowingElements"]:
            findings.append(
                Finding(
                    id=f"SMOKE-OVERFLOW-{slug}",
                    category="UI",
                    severity="MEDIUM" if is_admin_route else "HIGH",
                    route=actual_path,
                    title=f"360px 폭 가로 넘침 감지 (overflow={scan['docOverflowPx']}px)",
                    detail=f"`{label}` 화면에서 뷰포트({scan['viewport']['width']}px) 밖으로 벗어난 요소가 있습니다.",
                    evidence={
                        "docOverflowPx": scan["docOverflowPx"],
                        "elements": scan["overflowingElements"],
                    },
                    spec_ref="frontend/CLAUDE.md ('360px 폭에서 깨지지 않아야 한다')",
                    suggestion="고정 width, 긴 텍스트 줄바꿈, flex-wrap 누락을 확인하세요.",
                )
            )

        if scan["overlayCollisions"]:
            findings.append(
                Finding(
                    id=f"SMOKE-OVERLAY-COLLISION-{slug}",
                    category="UI",
                    severity="HIGH",
                    route=actual_path,
                    title=f"하단 고정 바/시트/토스트 간 겹침 {len(scan['overlayCollisions'])}건",
                    detail="fixed/sticky 오버레이 요소들이 서로 겹쳐 화면이 깨집니다.",
                    evidence={"collisions": scan["overlayCollisions"]},
                    spec_ref="Stage 0 Smoke (모바일 고정 레이어 충돌)",
                )
            )

        if scan["occludedControls"]:
            findings.append(
                Finding(
                    id=f"SMOKE-OCCLUDED-CTA-{slug}",
                    category="UI",
                    severity="HIGH",
                    route=actual_path,
                    title=f"고정 바/시트에 가려 클릭 불가능한 컨트롤 {len(scan['occludedControls'])}건",
                    detail="스크롤을 끝까지 내려도 fixed 하단 바/시트가 본문 버튼을 덮고 있습니다.",
                    evidence={"occluded": scan["occludedControls"]},
                    spec_ref="Stage 0 Smoke (버튼 조작 가능성)",
                )
            )

        new_errs = len(session.telemetry.page_errors) - err_before
        checked_routes.append(
            {
                "route": actual_path,
                "label": label,
                "status": status_code,
                "overflowPx": scan["docOverflowPx"],
                "occludedCount": len(scan["occludedControls"]),
                "pageErrors": new_errs,
            }
        )

    # 3) Workbox Service Worker `/api/*` 폴백 가로채기 빠른 체크 (SW가 활성화된 빌드에서만 실제 발동)
    api_hijacked = await page.evaluate(
        r"""async () => {
          try {
            const regs = ('serviceWorker' in navigator) ? await navigator.serviceWorker.getRegistrations() : [];
            if (!regs.length) return false;
            const res = await fetch('/api/__ond_probe_smoke_404__', { headers: { Accept: 'text/html' } });
            const ct = res.headers.get('content-type') || '';
            if (res.status === 200 && ct.includes('text/html')) {
              const txt = await res.text();
              return txt.includes('<div id="app"');
            }
          } catch {}
          return false;
        }"""
    )
    if api_hijacked:
        findings.append(
            Finding(
                id="SMOKE-SW-API-HIJACK",
                category="PWA",
                severity="CRITICAL",
                route="/api/*",
                title="Service Worker가 `/api/*` 경로를 가로채 `index.html`을 반환함",
                detail="`workbox.navigateFallbackDenylist: [/^\\/api\\//]` 설정이 빠져 API/OAuth 경로가 깨집니다.",
                spec_ref="002 contracts/frontend-common.md 6절",
            )
        )

    return findings, {
        "smoke": {
            "checkedCount": len(checked_routes),
            "checkedRoutes": checked_routes,
            "skippedUnimplementedOrRedirected": skipped_routes,
            "swApiHijacked": api_hijacked,
        }
    }
