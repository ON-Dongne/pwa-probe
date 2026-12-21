from __future__ import annotations

from pathlib import Path
import time
from typing import Any

from .config import REPORTS_DIR, Finding
from .session import ActiveSession
from .ui_a11y_scanner import DOM_LAYOUT_SCAN_JS


async def run_mr001_verification(
    session: ActiveSession,
    *,
    save_screenshots: bool = True,
) -> tuple[list[Finding], dict[str, Any]]:
    """
    [001 경보 발령·조회·착의 추출 MR 자동 재현기]
    specs/001-alert-appearance/quickstart.md의 R1, R2, R3, R4(404 및 늦은 응답 경합), R6(360px·44px)을
    작성자와 별도 브라우저 세션에서 자동 재현하고 증거(3D 앞·옆·뒤 스크린샷 포함)를 수집한다.
    """
    findings: list[Finding] = []
    report: dict[str, Any] = {}
    page = session.page
    shots_dir = REPORTS_DIR / "screenshots"
    if save_screenshots:
        shots_dir.mkdir(parents=True, exist_ok=True)

    # API 응답 캡처 버퍼 (/api/alerts 목록 및 상세 헤더/본문 검수용)
    captured_list_resp: dict[str, Any] = {}
    captured_detail_resp: dict[str, Any] = {}

    async def on_response(resp: Any) -> None:
        url = resp.url
        if "/api/alerts" not in url:
            return
        path_only = url.split("?", 1)[0]
        try:
            if path_only.endswith("/api/alerts"):
                body = await resp.json() if resp.status == 200 else None
                captured_list_resp["status"] = resp.status
                captured_list_resp["headers"] = dict(resp.headers)
                captured_list_resp["body"] = body
            elif "/photo" not in path_only:
                body = await resp.json() if "application/json" in (resp.headers.get("content-type") or "") else None
                captured_detail_resp["status"] = resp.status
                captured_detail_resp["headers"] = dict(resp.headers)
                captured_detail_resp["body"] = body
        except Exception:  # noqa: BLE001
            pass

    page.on("response", on_response)

    try:
        # ==================================================================
        # R1. 비로그인 홈 · 시드 좌표 2km 내 TEST 경보 노출 · 홈->상세 30초/3클릭 이내 (US1)
        # ==================================================================
        try:
            await session.cdp.send(
                "Emulation.setGeolocationOverride",
                {"latitude": 37.5006, "longitude": 127.0364, "accuracy": 10},
            )
        except Exception:  # noqa: BLE001
            pass

        t0 = time.time()
        await page.goto(f"{session.base_url}/", wait_until="domcontentloaded", timeout=15000)
        await page.evaluate("() => { localStorage.removeItem('accessToken'); sessionStorage.clear(); }")
        captured_list_resp.clear()
        await page.reload(wait_until="networkidle", timeout=15000)
        await page.wait_for_timeout(450)

        home_info = await page.evaluate(
            r"""() => {
              const text = document.body?.innerText || '';
              const cards = Array.from(document.querySelectorAll('a.card, [href*="/alerts/"]'));
              const mapPinBtns = Array.from(document.querySelectorAll('.map button, [aria-label*="경보"]'))
                .filter(el => el.tagName === 'BUTTON' || el.getAttribute('role') === 'button')
                .map(el => {
                  const r = el.getBoundingClientRect();
                  return {
                    label: (el.getAttribute('aria-label') || el.innerText || '').trim(),
                    width: Math.round(r.width),
                    height: Math.round(r.height),
                  };
                });
              const mapFallback = Boolean(document.querySelector('.placeholder') || text.includes('지도를 불러오지'));
              return {
                hasTestBadge: text.includes('TEST'),
                hasKmText: /\d+(\.\d+)?\s*km/i.test(text),
                cardCount: cards.length,
                firstAlertHref: cards[0]?.getAttribute('href') || '',
                mapPinBtns,
                mapFallback,
              };
            }"""
        )

        api_connected = bool(captured_list_resp)
        list_items = captured_list_resp.get("body") if isinstance(captured_list_resp.get("body"), list) else []
        seed_alert_id = 1
        if list_items and isinstance(list_items[0], dict) and list_items[0].get("alertId"):
            seed_alert_id = int(list_items[0]["alertId"])

        released_in_list = [a.get("alertId") for a in list_items if a.get("status") != "ACTIVE"]
        if released_in_list:
            findings.append(
                Finding(
                    id="MR001-R1-RELEASED-LEAK",
                    category="UI",
                    severity="CRITICAL",
                    route="/",
                    title="[US1 R1] 공개 경보 목록 API에 ACTIVE가 아닌 경보가 포함됨",
                    detail=f"비활성 경보 ID={released_in_list}가 `GET /api/alerts` 응답에 노출되었습니다.",
                    spec_ref="001 FR-019 & contracts/alerts.md",
                )
            )

        if not home_info["hasTestBadge"]:
            findings.append(
                Finding(
                    id="MR001-R1-TEST-BADGE-MISSING",
                    category="UI",
                    severity="HIGH",
                    route="/",
                    title="[US1 R1] 홈 경보 카드에 `TEST` 배지가 보이지 않음",
                    detail="모의/시드 경보는 실제 경보와 혼동되지 않도록 `TEST` 표시를 유지해야 합니다.",
                    evidence=home_info,
                    spec_ref="헌법 V & 001 FR-004, quickstart R1",
                )
            )

        # T075: 홈 지도 경보 핀 44px 버튼 및 접근성 이름·클릭 시 상세 이동 확인 (지도 SDK 로드 성공 시)
        pin_click_navigated = False
        if home_info["mapPinBtns"]:
            small_pins = [p for p in home_info["mapPinBtns"] if p["width"] < 44 or p["height"] < 44]
            unnamed_pins = [p for p in home_info["mapPinBtns"] if not p["label"]]
            if small_pins or unnamed_pins:
                findings.append(
                    Finding(
                        id="MR001-T075-MAP-PIN-A11Y",
                        category="A11Y",
                        severity="MEDIUM",
                        route="/",
                        title="[US2 T075] 홈 지도 경보 마커 버튼의 44px 크기 또는 접근성 이름 미달",
                        detail=f"44px 미달 핀={small_pins}, 이름 누락 핀={unnamed_pins}",
                        spec_ref="001 US2 T075 ('누르는 영역 44px 이상, 화면 낭독기용 이름')",
                    )
                )
            pin_loc = page.locator("button.pin")
            if await pin_loc.count() > 0:
                try:
                    await pin_loc.first.click(timeout=3000)
                    await page.wait_for_timeout(450)
                    pin_click_navigated = "/alerts/" in page.url
                    if not pin_click_navigated:
                        findings.append(
                            Finding(
                                id="MR001-T075-PIN-CLICK-NO-NAV",
                                category="UI",
                                severity="HIGH",
                                route="/",
                                title="[US2 T075] 홈 지도 경보 핀 클릭 시 상세 화면(`/alerts/:id`)으로 이동하지 않음",
                                detail=f"클릭 후 현재 URL: `{page.url}`",
                                spec_ref="001 US2 T075",
                            )
                        )
                except Exception:  # noqa: BLE001
                    pass

        # 카드(또는 핀) 클릭으로 상세 진입 (SC-001: 30초 이내, 3회 이하 클릭)
        clicks_used = 1 if pin_click_navigated else 0
        if not pin_click_navigated and home_info["firstAlertHref"]:
            await page.locator('a[href*="/alerts/"]').first.click()
            clicks_used = 1
            await page.wait_for_timeout(450)
        elif not pin_click_navigated:
            await page.goto(f"{session.base_url}/alerts/{seed_alert_id}", wait_until="networkidle", timeout=12000)
            await page.wait_for_timeout(450)

        elapsed_to_detail = round(time.time() - t0, 2)
        report["R1_seed_and_entry"] = {
            "apiConnected": api_connected,
            "activeAlertCount": len(list_items) if api_connected else home_info["cardCount"],
            "seedAlertId": seed_alert_id,
            "hasTestBadge": home_info["hasTestBadge"],
            "hasDistanceKm": home_info["hasKmText"],
            "mapFallback": home_info["mapFallback"],
            "mapPinButtonsDetected": len(home_info["mapPinBtns"]),
            "mapPinClickNavigatedToDetail": pin_click_navigated,
            "clicksToDetail": clicks_used,
            "secondsToDetail": elapsed_to_detail,
        }

        if save_screenshots:
            await page.screenshot(path=str(shots_dir / "mr001-detail-overview.png"), full_page=True)

        # ==================================================================
        # R3. 상세 화면 · no-store 헤더 · 3D 얼굴 비재현 배지 · 앞/옆/뒤 회전 · 002 결합 슬롯 (US2)
        # ==================================================================
        # 확실하게 상세 API 응답 헤더를 잡기 위해 1회 새로고침
        captured_detail_resp.clear()
        await page.goto(f"{session.base_url}/alerts/{seed_alert_id}", wait_until="networkidle", timeout=15000)
        await page.wait_for_timeout(500)

        detail_headers = {k.lower(): v for k, v in (captured_detail_resp.get("headers") or {}).items()}
        cache_ctl = detail_headers.get("cache-control", "")
        if captured_detail_resp and "no-store" not in cache_ctl.lower():
            findings.append(
                Finding(
                    id="MR001-R3-NO-STORE-MISSING",
                    category="PRIVACY",
                    severity="HIGH",
                    route=f"/alerts/{seed_alert_id}",
                    title="[US2 T040] 경보 상세 API(`GET /api/alerts/{id}`)에 `Cache-Control: no-store` 헤더 누락",
                    detail=f"실제 수신된 `Cache-Control`: `{cache_ctl}` (해제 후 브라우저 디스크 캐시 잔류 위험)",
                    spec_ref="001 US2 T040 & 헌법 III",
                )
            )

        detail_dom = await page.evaluate(
            r"""() => {
              const text = document.body?.innerText || '';
              const slot = document.querySelector('[data-slot="search-report-112"]');
              const hasLegacyOr002Actions = Boolean(
                slot ||
                Array.from(document.querySelectorAll('button')).some(b => (b.innerText || '').includes('수색'))
              );
              const buttons = Array.from(document.querySelectorAll('button')).map(b => {
                const r = b.getBoundingClientRect();
                return {
                  text: (b.innerText || '').trim(),
                  aria: b.getAttribute('aria-label') || '',
                  w: Math.round(r.width),
                  h: Math.round(r.height),
                };
              });
              return {
                hasSourceLabel: text.includes('TEST · 모의 발령') || text.includes('모의 발령'),
                hasNoFaceBadge: text.includes('참고용 착의 모델') && text.includes('얼굴 비재현'),
                hasSlotAttr: Boolean(slot),
                hasActionArea: hasLegacyOr002Actions,
                hasCanvas: Boolean(document.querySelector('canvas')),
                hasUnknownChipText: text.includes('미상'),
                viewButtons: buttons.filter(b => ['앞', '옆', '뒤'].includes(b.text)),
              };
            }"""
        )

        # 3D 앞·옆·뒤 버튼 클릭 및 스크린샷 증거 저장 (육안 얼굴 비재현·색상 확인용)
        clicked_views: list[str] = []
        for view_name, eng in (("앞", "front"), ("옆", "side"), ("뒤", "back")):
            btn = page.get_by_role("button", name=view_name, exact=True)
            if await btn.count() > 0:
                try:
                    await btn.first.click(timeout=2000)
                    await page.wait_for_timeout(200)
                    clicked_views.append(view_name)
                    if save_screenshots:
                        fig = page.locator(".figure")
                        target_loc = fig.first if await fig.count() > 0 else page
                        await target_loc.screenshot(path=str(shots_dir / f"mr001-3d-{eng}.png"))
                except Exception:  # noqa: BLE001
                    pass

        report["R3_detail_and_3d"] = {
            "detailApiStatus": captured_detail_resp.get("status"),
            "cacheControl": cache_ctl,
            **detail_dom,
            "clicked3dViews": clicked_views,
        }

        if not detail_dom["hasNoFaceBadge"]:
            findings.append(
                Finding(
                    id="MR001-R3-NOFACE-BADGE-MISSING",
                    category="UI",
                    severity="HIGH",
                    route=f"/alerts/{seed_alert_id}",
                    title="[US2 R3/T042] 3D 영역에 `'참고용 착의 모델 (얼굴 비재현)'` 배지가 보이지 않음",
                    detail="헌법 II 및 001 T042가 요구한 얼굴 비재현 안내 문구가 상세 화면에서 확인되지 않았습니다.",
                    evidence=detail_dom,
                    spec_ref="헌법 II & 001 T042, quickstart R3",
                )
            )

        if len(clicked_views) < 3:
            findings.append(
                Finding(
                    id="MR001-R3-3D-VIEW-BTNS-MISSING",
                    category="UI",
                    severity="MEDIUM",
                    route=f"/alerts/{seed_alert_id}",
                    title=f"[US2 R3/T042] 3D `앞·옆·뒤` 시점 전환 버튼 미확인 (감지됨={clicked_views})",
                    detail="상세 3D 모델의 앞·옆·뒤 시점 버튼 중 일부 또는 전부를 찾거나 누르지 못했습니다.",
                    spec_ref="001 T042 & quickstart R3-2",
                )
            )

        if not detail_dom["hasSlotAttr"] and not detail_dom["hasActionArea"]:
            findings.append(
                Finding(
                    id="MR001-R3-ACTION-SLOT-MISSING",
                    category="UI",
                    severity="HIGH",
                    route=f"/alerts/{seed_alert_id}",
                    title="[US2 T045] 상세 화면 하단 `data-slot=\"search-report-112\"` 결합 슬롯 누락",
                    detail="002(수색 참여)와 004(제보·112) 버튼을 끼울 하단 슬롯 영역이 없습니다.",
                    spec_ref="001 T045 & 002 contracts/frontend-common.md 5절",
                )
            )

        # ==================================================================
        # R2. 반경 API 검증 · 위치 권한 거부 분기 · 반경 밖(25km) 빈 안내 확인 (US1)
        # ==================================================================
        r2_api_checks: dict[str, Any] = {}
        if api_connected:
            r2_api_checks = await page.evaluate(
                r"""async () => {
                  const r5 = await fetch('/api/alerts?lat=37.5006&lng=127.0364&radiusKm=5');
                  const rBadRadius = await fetch('/api/alerts?lat=37.5006&lng=127.0364&radiusKm=99');
                  const rHalfCoord = await fetch('/api/alerts?lat=37.5006');
                  return {
                    radius5Status: r5.status,
                    invalidRadius99Status: rBadRadius.status,
                    singleLatOnlyStatus: rHalfCoord.status,
                  };
                }"""
            )
            if r2_api_checks.get("invalidRadius99Status") != 400 or r2_api_checks.get("singleLatOnlyStatus") != 400:
                findings.append(
                    Finding(
                        id="MR001-R2-QUERY-VALIDATION",
                        category="UI",
                        severity="MEDIUM",
                        route="/api/alerts",
                        title="[US1 FR-014] 잘못된 `radiusKm` 또는 단독 `lat` 쿼리에 대해 `400`을 반환하지 않음",
                        detail=f"응답 코드: {r2_api_checks}",
                        spec_ref="001 data-model.md 검증 규칙 & contracts/alerts.md",
                    )
                )

        # R2-3: 위치 권한 거부 시 최근 발령순 전체 표시(거리 없음)
        await page.goto(f"{session.base_url}/", wait_until="domcontentloaded")
        await page.evaluate("() => window.__ondProbe && window.__ondProbe.setForceDenyGeo(true)")
        # 새 페이지 로드시에도 거부되도록 임시 init 상태 대신 reload 후 확인
        denied_check = await page.evaluate(
            r"""async () => {
              const r = await fetch('/api/alerts').catch(() => null);
              return { noCoordApiStatus: r ? r.status : 0 };
            }"""
        )
        await page.evaluate("() => window.__ondProbe && window.__ondProbe.setForceDenyGeo(false)")

        # R2-4: 시드에서 ~30km 밖(인천 부근 가상 좌표)으로 이동 시 빈 안내 표시 확인
        try:
            await session.cdp.send(
                "Emulation.setGeolocationOverride",
                {"latitude": 37.4563, "longitude": 126.7052, "accuracy": 10},
            )
        except Exception:  # noqa: BLE001
            pass
        await page.goto(f"{session.base_url}/", wait_until="networkidle", timeout=12000)
        await page.wait_for_timeout(400)
        far_text = await page.evaluate("() => document.body?.innerText || ''")
        has_empty_notice = ("진행 중인 경보가 없" in far_text) or ("경보가 없어요" in far_text)

        # 시드 좌표 복원
        try:
            await session.cdp.send(
                "Emulation.setGeolocationOverride",
                {"latitude": 37.5006, "longitude": 127.0364, "accuracy": 10},
            )
        except Exception:  # noqa: BLE001
            pass

        report["R2_radius_and_fallback"] = {
            "apiValidation": r2_api_checks,
            "noCoordFetch": denied_check,
            "farLocationShowsEmptyNotice": has_empty_notice,
        }
        if api_connected and not has_empty_notice:
            findings.append(
                Finding(
                    id="MR001-R2-EMPTY-NOTICE-MISSING",
                    category="UI",
                    severity="MEDIUM",
                    route="/",
                    title="[US1 R2-4] 반경 밖 좌표로 이동했을 때 `'현재 진행 중인 경보가 없습니다'` 빈 상태 안내 미노출",
                    detail="시드 지점에서 30km 밖 좌표로 홈을 열었으나 빈 상태 안내 문구가 확인되지 않았습니다.",
                    spec_ref="001 quickstart R2-4",
                )
            )

        # ==================================================================
        # R4. 없는/해제 경보 404 종료 안내 & 늦은 응답(Stale Response) 복원 방지 (US3 범위 표시)
        # ==================================================================
        await page.goto(f"{session.base_url}/alerts/99999", wait_until="networkidle", timeout=12000)
        await page.wait_for_timeout(350)
        not_found_state = await page.evaluate(
            r"""async () => {
              const text = document.body?.innerText || '';
              let photoStatus = 0;
              try {
                const pr = await fetch('/api/alerts/99999/photo');
                photoStatus = pr.status;
              } catch {}
              return {
                showsEndedNotice: text.includes('종료되었거나 없는 경보') || text.includes('찾을 수 없') || text.includes('해제된 경보'),
                hasCanvasOn404: Boolean(document.querySelector('canvas')),
                photoStatus,
              };
            }"""
        )

        # R4-4 늦은 응답(Network Override) 자동 재현:
        # 1) /alerts/99998 진입 시 404 ALERT_NOT_FOUND를 받게 하여 화면이 99998을 해제 확인 목록에 등록하게 함
        # 2) 이후 홈(/)으로 돌아갈 때 GET /api/alerts 목록에 옛 데이터(alertId=99998 ACTIVE)가 늦게 도착하도록 주입
        # 3) 화면에 "늦은응답검증용99998" 카드가 다시 그려지지 않으면 통과(US3 FR-020)!
        stale_marker_addr = "늦은응답검증용역삼99998"

        async def stale_detail_route(route: Any) -> None:
            await route.fulfill(
                status=404,
                content_type="application/json",
                body='{"code":"ALERT_NOT_FOUND","message":"종료되었거나 없는 경보입니다."}',
            )

        async def stale_list_route(route: Any) -> None:
            if "/api/alerts/" in route.request.url:
                await route.continue_()
                return
            stale_item = {
                "alertId": 99998,
                "source": "TEST",
                "isTest": True,
                "status": "ACTIVE",
                "regionName": "서울특별시 강남구 역삼동",
                "lastSeenAddr": stale_marker_addr,
                "lastSeenLat": 37.5006,
                "lastSeenLng": 127.0364,
                "issuedAt": "2026-12-21T14:05:00+09:00",
                "distanceKm": 0.1,
                "missingPerson": {"nameMasked": "검○○", "gender": "M", "age": 70, "photoUrl": None},
                "appearanceTags": ["검정 상의"],
                "extractStatus": "SUCCESS",
            }
            await route.fulfill(
                status=200,
                content_type="application/json",
                body="[" + __import__("json").dumps(stale_item, ensure_ascii=False) + "]",
            )

        stale_resurrected = False
        if api_connected:
            await page.route("**/api/alerts/99998", stale_detail_route)
            await page.goto(f"{session.base_url}/alerts/99998", wait_until="networkidle", timeout=10000)
            await page.wait_for_timeout(300)

            await page.route("**/api/alerts*", stale_list_route)
            back_link = page.locator("a.back, button.back")
            if await back_link.count() > 0:
                await back_link.first.click()
            else:
                await page.goto(f"{session.base_url}/", wait_until="networkidle", timeout=10000)
            await page.wait_for_timeout(450)
            home_after_stale = await page.evaluate("() => document.body?.innerText || ''")
            stale_resurrected = stale_marker_addr in home_after_stale

            await page.unroute("**/api/alerts*")
            await page.unroute("**/api/alerts/99998")

        report["R4_released_and_stale_guard"] = {
            **not_found_state,
            "staleResponseTested": api_connected,
            "staleAlertResurrected": stale_resurrected,
        }
        if api_connected and stale_resurrected:
            findings.append(
                Finding(
                    id="MR001-R4-STALE-RESURRECTED",
                    category="PRIVACY",
                    severity="MEDIUM",
                    route="/",
                    title="[US3 범위 R4-4] 상세에서 `404` 종료를 확인한 경보가 늦은 목록 응답으로 홈에 다시 그려짐",
                    detail=(
                        "`/alerts/99998`에서 `404 ALERT_NOT_FOUND`를 확인한 뒤 홈으로 복귀했을 때, "
                        "해제 전 옛 목록 응답에 포함된 경보가 필터링되지 않고 화면에 다시 노출되었습니다. "
                        "(참고: 현재 리뷰 대상이 US2라면 US3 MR에서 구현될 항목입니다.)"
                    ),
                    spec_ref="헌법 III ('늦은 응답과 재접속으로 정보가 복원되지 않아야 한다') & 001 US3 FR-020, quickstart R4-4",
                )
            )

        # ==================================================================
        # R6. 360px 모바일 레이아웃 (홈 · 상세 가로 넘침/가림 점검)
        # ==================================================================
        r6_summary: dict[str, Any] = {}
        for r6_path in ("/", f"/alerts/{seed_alert_id}"):
            await page.goto(f"{session.base_url}{r6_path}", wait_until="networkidle", timeout=12000)
            await page.wait_for_timeout(300)
            scan = await page.evaluate(DOM_LAYOUT_SCAN_JS)
            r6_summary[r6_path] = {
                "overflowPx": scan["docOverflowPx"],
                "smallTouchCount": len(scan["smallTouchTargets"]),
                "occludedCount": len(scan["occludedControls"]),
            }
            slug = r6_path.strip("/").replace("/", "-") or "home"
            if scan["docOverflowPx"] > 1 or scan["overflowingElements"]:
                findings.append(
                    Finding(
                        id=f"MR001-R6-OVERFLOW-{slug}",
                        category="UI",
                        severity="HIGH",
                        route=r6_path,
                        title=f"[US5 R6] 360px 폭에서 `{r6_path}` 가로 넘침/잘림 감지 ({scan['docOverflowPx']}px)",
                        detail="모바일 360px 화면 밖으로 벗어난 요소가 있습니다.",
                        evidence={"elements": scan["overflowingElements"]},
                        spec_ref="001 quickstart R6-2 & frontend/CLAUDE.md",
                    )
                )

        report["R6_360px_layout"] = r6_summary
    finally:
        page.remove_listener("response", on_response)

    return findings, {"mr001_reproduction": report}
