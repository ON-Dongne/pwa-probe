from __future__ import annotations

from typing import Any

from .config import Finding
from .session import ActiveSession

# 현재 프로토타입 경로 + 001/002 SDD 신규 경로를 모두 아우르는 점검 목록
DEFAULT_MOBILE_ROUTES: list[tuple[str, str]] = [
    ("/", "홈 (경보 지도·목록)"),
    ("/alerts/1", "실종자 상세 (3D 착의·원문·수색 진입)"),
    ("/status", "수색 현황 (002 SDD 합산 밀집도 탭)"),
    ("/alerts/1/zones", "구역 선택 지도 (레거시 프로토타입·바텀시트)"),
    ("/alerts/1/searching", "수색 진행 중 (경과시간·이동경로·종료)"),
    ("/alerts/1/report", "목격 제보 작성 (사진·위치·112 링크)"),
    ("/my", "마이 (수색 참여 통계·기록·반경)"),
    ("/onboard", "온보딩/로그인 (레거시 프로토타입)"),
    ("/admin", "관리자 대시보드 (360px 반응형 점검)"),
    ("/admin/alerts/new", "모의 경보 발령 (360px 반응형 점검)"),
]

DOM_LAYOUT_SCAN_JS = r"""
() => {
  const physicalCssWidth = Math.round(
    (window.visualViewport ? window.visualViewport.width * window.visualViewport.scale : 0) ||
    window.outerWidth ||
    window.innerWidth
  );
  const vw = Math.min(window.innerWidth, physicalCssWidth);
  const vh = window.innerHeight;
  const viewportZoomedOutPx = Math.max(0, Math.round((window.innerWidth - vw) * 10) / 10);
  const docOverflowPx = Math.max(
    viewportZoomedOutPx,
    Math.round((document.documentElement.scrollWidth - vw) * 10) / 10
  );

  const isVisible = (el) => {
    if (!el || !(el instanceof Element)) return false;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || Number(style.opacity) === 0) {
      return false;
    }
    const r = el.getBoundingClientRect();
    return r.width > 0.5 && r.height > 0.5;
  };

  const describeEl = (el) => {
    const tag = el.tagName.toLowerCase();
    const id = el.id ? `#${el.id}` : '';
    const cls = el.className && typeof el.className === 'string'
      ? '.' + el.className.trim().split(/\s+/).slice(0, 2).join('.')
      : '';
    const label = (
      el.getAttribute('aria-label') ||
      el.innerText ||
      el.getAttribute('placeholder') ||
      el.getAttribute('href') ||
      ''
    ).trim().replace(/\s+/g, ' ').slice(0, 40);
    return { selector: `${tag}${id}${cls}`, label };
  };

  const insideHorizScroller = (el) => {
    let cur = el.parentElement;
    while (cur && cur !== document.body && cur !== document.documentElement) {
      const ox = window.getComputedStyle(cur).overflowX;
      if (ox === 'auto' || ox === 'scroll' || ox === 'hidden' || ox === 'clip') {
        return true;
      }
      cur = cur.parentElement;
    }
    return false;
  };

  // 1) 화면 밖으로 삐져나간 요소 탐색
  const overflowingElements = [];
  for (const el of document.querySelectorAll('body *')) {
    if (!isVisible(el) || insideHorizScroller(el)) continue;
    const r = el.getBoundingClientRect();
    if (r.right > vw + 2 || r.left < -2) {
      const info = describeEl(el);
      overflowingElements.push({
        ...info,
        left: Math.round(r.left),
        right: Math.round(r.right),
        viewportWidth: vw,
      });
      if (overflowingElements.length >= 6) break;
    }
  }

  // 2) 인터랙티브 요소 터치 영역 (44x44px 기준, CLAUDE.md & FR-025)
  const interactiveSelector = [
    'button',
    'a[href]',
    'input:not([type="hidden"])',
    'select',
    'textarea',
    'summary',
    '[role="button"]',
    '[role="tab"]',
    '[role="radio"]',
    '[role="switch"]',
    'label',
  ].join(',');

  const seen = new Set();
  const smallTouchTargets = [];
  const interactiveRects = [];

  for (const el of document.querySelectorAll(interactiveSelector)) {
    if (!isVisible(el)) continue;
    if (el.tagName === 'LABEL') {
      const hiddenInput = el.querySelector('input[type="file"], input[hidden]');
      if (!hiddenInput) continue;
    }
    if (seen.has(el)) continue;
    seen.add(el);

    const r = el.getBoundingClientRect();
    const info = describeEl(el);
    const item = {
      ...info,
      width: Math.round(r.width * 10) / 10,
      height: Math.round(r.height * 10) / 10,
      top: Math.round(r.top),
      bottom: Math.round(r.bottom),
      left: Math.round(r.left),
      right: Math.round(r.right),
    };
    interactiveRects.push({ el, item });

    if (r.width < 43.5 || r.height < 43.5) {
      smallTouchTargets.push(item);
    }
  }

  // 3) Fixed / Sticky 오버레이끼리의 충돌 및 본문 버튼 가림(Occlusion) 검사
  const fixedOverlays = [];
  for (const el of document.querySelectorAll('body *')) {
    if (!isVisible(el)) continue;
    const pos = window.getComputedStyle(el).position;
    if (pos === 'fixed' || pos === 'sticky') {
      const r = el.getBoundingClientRect();
      fixedOverlays.push({
        el,
        ...describeEl(el),
        position: pos,
        rect: {
          top: Math.round(r.top),
          bottom: Math.round(r.bottom),
          left: Math.round(r.left),
          right: Math.round(r.right),
          width: Math.round(r.width),
          height: Math.round(r.height),
        },
      });
    }
  }

  const rectOverlapArea = (a, b) => {
    const x = Math.max(0, Math.min(a.right, b.right) - Math.max(a.left, b.left));
    const y = Math.max(0, Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top));
    return { x, y, area: x * y };
  };

  const overlayCollisions = [];
  for (let i = 0; i < fixedOverlays.length; i++) {
    for (let j = i + 1; j < fixedOverlays.length; j++) {
      const A = fixedOverlays[i];
      const B = fixedOverlays[j];
      if (A.el.contains(B.el) || B.el.contains(A.el)) continue;
      const ov = rectOverlapArea(A.rect, B.rect);
      if (ov.x > 3 && ov.y > 3) {
        overlayCollisions.push({
          first: `${A.selector} (${A.label})`,
          second: `${B.selector} (${B.label})`,
          overlapPx: `${ov.x}x${ov.y}`,
        });
      }
    }
  }

  // 페이지 맨 아래까지 스크롤했을 때 여전히 하단 fixed 오버레이에 가려 클릭 불가능한 버튼이 있는지 검사
  const prevScrollY = window.scrollY;
  window.scrollTo(0, document.documentElement.scrollHeight);
  const occludedControls = [];
  for (const { el, item } of interactiveRects) {
    // fixed 오버레이 내부 요소는 제외
    if (fixedOverlays.some((fo) => fo.el === el || fo.el.contains(el))) continue;
    const r = el.getBoundingClientRect();
    if (r.top < 0 || r.bottom > vh || r.width < 2 || r.height < 2) continue;
    const cx = r.left + r.width / 2;
    const cy = r.top + r.height / 2;
    const hit = document.elementFromPoint(cx, cy);
    if (hit && hit !== el && !el.contains(hit) && !hit.contains(el)) {
      const blockerOverlay = fixedOverlays.find((fo) => fo.el === hit || fo.el.contains(hit));
      if (blockerOverlay) {
        occludedControls.push({
          target: `${item.selector} (${item.label})`,
          blockedBy: `${blockerOverlay.selector} (${blockerOverlay.label})`,
          atPoint: { x: Math.round(cx), y: Math.round(cy) },
        });
      }
    }
  }
  window.scrollTo(0, prevScrollY);

  // 4) 색상 명도 대비(WCAG Contrast) 간이 스캔
  const parseRgba = (s) => {
    const m = s && s.match(/rgba?\(([\d.]+),\s*([\d.]+),\s*([\d.]+)(?:,\s*([\d.]+))?\)/);
    if (!m) return null;
    return [Number(m[1]), Number(m[2]), Number(m[3]), m[4] === undefined ? 1 : Number(m[4])];
  };
  const resolveBg = (el) => {
    let cur = el;
    while (cur && cur instanceof Element) {
      const c = parseRgba(window.getComputedStyle(cur).backgroundColor);
      if (c && c[3] >= 0.85) return c;
      cur = cur.parentElement;
    }
    return [255, 255, 255, 1];
  };
  const lum = ([r, g, b]) => {
    const f = (v) => {
      const x = v / 255;
      return x <= 0.03928 ? x / 12.92 : Math.pow((x + 0.055) / 1.055, 2.4);
    };
    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
  };
  const contrastRatio = (c1, c2) => {
    const l1 = lum(c1);
    const l2 = lum(c2);
    return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
  };

  const lowContrast = [];
  for (const el of document.querySelectorAll('button, a, .banner, .tag, span, p, b, h1, h2')) {
    if (!isVisible(el)) continue;
    const directText = Array.from(el.childNodes)
      .filter((n) => n.nodeType === Node.TEXT_NODE)
      .map((n) => n.textContent.trim())
      .join('');
    if (!directText) continue;
    const st = window.getComputedStyle(el);
    const fg = parseRgba(st.color);
    if (!fg || fg[3] < 0.7) continue;
    const bg = resolveBg(el);
    const ratio = contrastRatio(fg, bg);
    const fontSize = parseFloat(st.fontSize) || 14;
    const bold = parseInt(st.fontWeight, 10) >= 700;
    const minRatio = (fontSize >= 18.66 || (bold && fontSize >= 14)) ? 3.0 : 4.5;
    if (ratio < minRatio) {
      lowContrast.push({
        ...describeEl(el),
        ratio: Math.round(ratio * 100) / 100,
        required: minRatio,
        fontSize: Math.round(fontSize),
      });
      if (lowContrast.length >= 6) break;
    }
  }

  return {
    viewport: { width: vw, height: vh },
    docOverflowPx,
    overflowingElements,
    smallTouchTargets,
    overlayCollisions,
    occludedControls,
    lowContrast,
  };
}
"""

INTERACTIVE_AX_ROLES = {
    "button",
    "link",
    "textbox",
    "searchbox",
    "combobox",
    "checkbox",
    "radio",
    "switch",
    "tab",
    "slider",
}


async def _audit_cdp_ax_tree(session: ActiveSession, route: str) -> list[Finding]:
    """토스 Cake 방식: CDP Accessibility.getFullAXTree를 직접 읽어 이름 없는 컨트롤과 중복 모호성을 검출한다."""
    findings: list[Finding] = []
    try:
        res = await session.cdp.send("Accessibility.getFullAXTree")
    except Exception:  # noqa: BLE001
        return findings

    nodes: list[dict[str, Any]] = res.get("nodes", [])
    unnamed: list[str] = []
    role_name_counts: dict[tuple[str, str], int] = {}

    for node in nodes:
        if node.get("ignored"):
            continue
        role = str((node.get("role") or {}).get("value") or "").lower()
        if role not in INTERACTIVE_AX_ROLES:
            continue
        name = str((node.get("name") or {}).get("value") or "").strip()
        if not name:
            unnamed.append(f"role={role} (backendDOMNodeId={node.get('backendDOMNodeId')})")
        else:
            key = (role, name)
            role_name_counts[key] = role_name_counts.get(key, 0) + 1

    if unnamed:
        findings.append(
            Finding(
                id=f"A11Y-UNNAMED-{route.strip('/') or 'home'}",
                category="A11Y",
                severity="HIGH",
                route=route,
                title=f"접근성 이름(Accessible Name)이 비어 있는 인터랙티브 요소 {len(unnamed)}건",
                detail=(
                    "스크린 리더 및 접근성 트리 기반 E2E 테스트(Cake 방식)에서 요소를 식별할 수 없습니다: "
                    + ", ".join(unnamed[:5])
                ),
                evidence={"unnamed_nodes": unnamed[:8]},
                spec_ref="웹 접근성(WCAG 4.1.2) / 접근성 기반 E2E 테스트 식별성",
                suggestion="아이콘/스위치 버튼이나 입력창에 `aria-label` 또는 연결된 `<label>` 텍스트를 지정하세요.",
            )
        )

    ambiguous = [
        f"{role}('{name}') x{cnt}"
        for (role, name), cnt in role_name_counts.items()
        if cnt > 1
    ]
    if ambiguous:
        findings.append(
            Finding(
                id=f"A11Y-AMBIGUOUS-{route.strip('/') or 'home'}",
                category="A11Y",
                severity="LOW",
                route=route,
                title=f"동일한 역할+이름을 가진 중복 컨트롤 {len(ambiguous)}종",
                detail=(
                    "한 화면에 같은 role+name 요소가 여러 개 있으면 스크린 리더 및 접근성 기반 셀렉터가 모호해집니다: "
                    + ", ".join(ambiguous[:5])
                ),
                evidence={"duplicates": ambiguous},
                spec_ref="접근성 트리 고유 식별성 (Toss Cake role+name 전략)",
                suggestion="목록 내 반복 버튼(예: '해제')에는 `aria-label=\"#1 경보 해제\"`처럼 대상 맥락을 포함하세요.",
            )
        )

    return findings


async def run_ui_a11y_scan(
    session: ActiveSession,
    routes: list[tuple[str, str]] | None = None,
) -> tuple[list[Finding], dict[str, Any]]:
    """모든 대상 화면을 360px 모바일 뷰포트(및 소형 360x640)에서 순회하며 UI·레이아웃·접근성 버그를 전수 스캔한다."""
    target_routes = routes or DEFAULT_MOBILE_ROUTES
    findings: list[Finding] = []
    scanned_summary: list[dict[str, Any]] = []

    for route_path, label in target_routes:
        full_url = f"{session.base_url}{route_path}"
        try:
            await session.page.goto(full_url, wait_until="networkidle", timeout=12000)
        except Exception:  # noqa: BLE001
            await session.page.goto(full_url, wait_until="domcontentloaded", timeout=12000)
        await session.page.wait_for_timeout(350)

        actual_path = session.page.url.replace(session.base_url, "") or "/"
        if route_path != "/" and actual_path == "/":
            # 아직 미구현된 SDD 경로(예: /status가 catch-all로 / 리다이렉트된 경우)
            findings.append(
                Finding(
                    id=f"SDD-ROUTE-MISSING-{route_path.strip('/').replace('/', '-')}",
                    category="UI",
                    severity="INFO",
                    route=route_path,
                    title=f"`{route_path}` ({label}) 경로가 `/`로 리다이렉트됨 (미구현 또는 폐기 경로)",
                    detail=f"`{route_path}` 진입 시 `{actual_path}`로 이동했습니다.",
                    spec_ref="002 contracts/frontend-common.md 2절 라우터 구조",
                    suggestion="002 구현 브랜치라면 라우터 등록 여부를 확인하세요.",
                )
            )
            continue

        # 상세 화면의 <details> 원문 토글이 있으면 펼친 상태에서도 레이아웃 깨짐을 함께 점검
        details_summary = session.page.locator("details > summary")
        if await details_summary.count() > 0:
            try:
                await details_summary.first.click(timeout=1500)
                await session.page.wait_for_timeout(120)
            except Exception:  # noqa: BLE001
                pass

        scan: dict[str, Any] = await session.page.evaluate(DOM_LAYOUT_SCAN_JS)
        slug = route_path.strip("/").replace("/", "-") or "home"

        scanned_summary.append(
            {
                "route": route_path,
                "label": label,
                "viewport": scan["viewport"],
                "docOverflowPx": scan["docOverflowPx"],
                "smallTouchCount": len(scan["smallTouchTargets"]),
                "overlayCollisionCount": len(scan["overlayCollisions"]),
                "occludedControlCount": len(scan["occludedControls"]),
                "lowContrastCount": len(scan["lowContrast"]),
            }
        )

        if scan["docOverflowPx"] > 1 or scan["overflowingElements"]:
            findings.append(
                Finding(
                    id=f"UI-OVERFLOW-{slug}",
                    category="UI",
                    severity="HIGH",
                    route=route_path,
                    title=f"360px 모바일 폭에서 가로 넘침 감지 (overflow={scan['docOverflowPx']}px)",
                    detail=(
                        f"`{label}` 화면에서 뷰포트({scan['viewport']['width']}px) 밖으로 벗어난 요소가 있습니다."
                    ),
                    evidence={
                        "docOverflowPx": scan["docOverflowPx"],
                        "elements": scan["overflowingElements"],
                    },
                    spec_ref="frontend/CLAUDE.md ('360px 폭에서 깨지지 않아야 한다') & FR-025",
                    suggestion="고정 너비·`white-space: nowrap`·flex 줄바꿈(`flex-wrap: wrap`) 누락을 점검하세요.",
                )
            )

        if scan["smallTouchTargets"]:
            examples = [
                f"{t['selector']}('{t['label']}' -> {t['width']}x{t['height']}px)"
                for t in scan["smallTouchTargets"][:5]
            ]
            findings.append(
                Finding(
                    id=f"UI-TOUCH-44-{slug}",
                    category="UI",
                    severity="MEDIUM",
                    route=route_path,
                    title=f"최소 터치 영역(44x44px) 미달 컨트롤 {len(scan['smallTouchTargets'])}건",
                    detail="모바일 한 손 조작 시 오터치를 유발하는 작은 요소: " + ", ".join(examples),
                    evidence={"targets": scan["smallTouchTargets"][:8]},
                    spec_ref="frontend/CLAUDE.md ('터치 영역은 최소 44px') & 002 quickstart R7",
                    suggestion="`min-height: var(--tap)`(44px) 및 `min-width: 44px`(또는 인라인 링크 패딩)를 부여하세요.",
                )
            )

        if scan["overlayCollisions"]:
            findings.append(
                Finding(
                    id=f"UI-OVERLAY-COLLISION-{slug}",
                    category="UI",
                    severity="HIGH",
                    route=route_path,
                    title=f"고정 바/시트/토스트 간 레이아웃 겹침 {len(scan['overlayCollisions'])}건",
                    detail="하단 탭·바텀시트·수색 토스트 등 fixed 요소들이 서로 겹칩니다.",
                    evidence={"collisions": scan["overlayCollisions"]},
                    spec_ref="002 FR-007 & contracts/frontend-common.md 3절",
                    suggestion="`bottom: calc(68px + env(safe-area-inset-bottom))` 오프셋과 실제 탭 높이를 일치시키세요.",
                )
            )

        if scan["occludedControls"]:
            findings.append(
                Finding(
                    id=f"UI-OCCLUDED-CTA-{slug}",
                    category="UI",
                    severity="HIGH",
                    route=route_path,
                    title=f"하단 스크롤 끝에서도 고정 오버레이에 가려 눌리지 않는 컨트롤 {len(scan['occludedControls'])}건",
                    detail="페이지 최하단까지 스크롤해도 fixed 바텀시트/하단탭이 본문 요소를 가립니다.",
                    evidence={"occluded": scan["occludedControls"]},
                    spec_ref="002 FR-007 & FR-025 (360px 겹침 금지)",
                    suggestion="컨테이너 `padding-bottom` 또는 하단 `.spacer` 높이를 고정 시트+탭 합산 높이보다 크게 확보하세요.",
                )
            )

        if scan["lowContrast"]:
            findings.append(
                Finding(
                    id=f"A11Y-CONTRAST-{slug}",
                    category="A11Y",
                    severity="LOW",
                    route=route_path,
                    title=f"텍스트 명도 대비(WCAG AA) 미달 의심 요소 {len(scan['lowContrast'])}건",
                    detail="야외 주간 수색 환경에서 가독성이 떨어질 수 있는 낮은 대비 텍스트가 감지되었습니다.",
                    evidence={"items": scan["lowContrast"]},
                    spec_ref="002 contracts/frontend-common.md 6절 (브랜드 토큰 AA 대비)",
                    suggestion="`tokens.css`의 `--mute` / `--on` / 배지 배경-글자 조합 명도 대비를 확인하세요.",
                )
            )

        findings.extend(await _audit_cdp_ax_tree(session, route_path))

    # 에뮬레이션 모드일 때는 소형 단말(360x640, 주소창 노출 상태와 유사)에서 바텀시트/토스트 겹침 추가 스트레스 체크
    if session.target == "emulate":
        orig_vp = session.page.viewport_size or {"width": 360, "height": 800}
        await session.page.set_viewport_size({"width": 360, "height": 640})
        for stress_route in ("/alerts/1", "/alerts/1/zones", "/alerts/1/searching"):
            try:
                await session.page.goto(f"{session.base_url}{stress_route}", wait_until="domcontentloaded", timeout=8000)
                await session.page.wait_for_timeout(300)
                actual = session.page.url.replace(session.base_url, "") or "/"
                if actual == "/":
                    continue
                stress_scan = await session.page.evaluate(DOM_LAYOUT_SCAN_JS)
                if stress_scan["occludedControls"]:
                    slug = stress_route.strip("/").replace("/", "-")
                    findings.append(
                        Finding(
                            id=f"UI-COMPACT640-OCCLUDED-{slug}",
                            category="UI",
                            severity="MEDIUM",
                            route=stress_route,
                            title=f"소형 뷰포트(360x640, 모바일 주소창 노출 높이)에서 하단 컨트롤 가림 {len(stress_scan['occludedControls'])}건",
                            detail="모바일 브라우저 상·하단 바가 열려 유효 높이가 640px로 줄어들 때 요소가 가려집니다.",
                            evidence={"occluded": stress_scan["occludedControls"]},
                            spec_ref="모바일 100dvh / 주소창 노출 대응",
                            suggestion="바텀시트 높이를 측정해 본문 하단 여백을 동적으로 확보하세요.",
                        )
                    )
            except Exception:  # noqa: BLE001
                pass
        await session.page.set_viewport_size(orig_vp)

    return findings, {"ui_scanned_routes": scanned_summary}
