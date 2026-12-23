from __future__ import annotations

import time
from typing import Any

from .config import Finding
from .session import ActiveSession


async def run_track_simulation(session: ActiveSession) -> tuple[list[Finding], dict[str, Any]]:
    """
    002 시민 수색 참여·이동 경로 기록·오프라인 재시도·경보 해제(원자료 파기) 시나리오를
    CDP 센서/네트워크 제어 및 계측 훅으로 자동 검증한다.
    """
    findings: list[Finding] = []
    results: dict[str, Any] = {}
    page = session.page

    # ------------------------------------------------------------------
    # T-A. 비로그인 공개 홈/상세 열람 및 불필요한 /users/me 호출 점검 (FR-001)
    # ------------------------------------------------------------------
    await page.goto(session.base_url + "/", wait_until="domcontentloaded", timeout=12000)
    await page.evaluate("() => { localStorage.removeItem('accessToken'); sessionStorage.clear(); }")
    req_start_idx = len(session.telemetry.tracked_requests)
    await page.reload(wait_until="networkidle", timeout=12000)
    await page.wait_for_timeout(300)

    public_reqs = session.telemetry.tracked_requests[req_start_idx:]
    unauth_me_calls = [r for r in public_reqs if "/users/me" in r["url"]]
    has_unauth_me_code = await page.evaluate(
        "() => Boolean(localStorage.getItem('accessToken') === null && document.querySelector('.bar b')?.textContent?.trim())"
    )
    results["T_A_public_home"] = {
        "api_users_me_requests": len(unauth_me_calls),
        "rendered_mock_me_without_token": has_unauth_me_code,
    }
    if unauth_me_calls or has_unauth_me_code:
        findings.append(
            Finding(
                id="TRACK-PUBLIC-AUTH-GUARD",
                category="TRACK",
                severity="MEDIUM",
                route="/",
                title="비로그인 공개 홈(`/`)에서 인증 토큰 없이 사용자 정보(`getMe`)를 조회·표시함",
                detail=(
                    "`accessToken`이 없는 비로그인 상태에서도 `HomeView`가 `getMe()`를 호출합니다. "
                    "`VITE_USE_MOCK=false` 실서버 연결 시 공개 홈 진입 즉시 `401 UNAUTHORIZED`가 발생합니다."
                ),
                evidence=results["T_A_public_home"],
                spec_ref="002 FR-001 & contracts/frontend-common.md 1절 ('토큰이 있을 때만 /api/users/me 호출')",
                suggestion="`userStore` 또는 `HomeView.vue`에서 `localStorage.getItem('accessToken')` 존재 시에만 `getMe()`를 호출하세요.",
            )
        )

    # ------------------------------------------------------------------
    # T-B. 수색 진입 · Wake Lock · 연속 GPS 스트림(정상/50m오차/65초단절/15m/s점프) 시뮬레이션
    # ------------------------------------------------------------------
    await page.goto(session.base_url + "/alerts/1", wait_until="domcontentloaded", timeout=12000)
    await page.wait_for_timeout(350)

    # 접근성 역할+이름 기반으로 '수색 참여하기' 클릭 (002 로그인 시트 또는 레거시 구역 선택 모두 대응)
    join_btn = page.get_by_role("button", name="수색 참여하기")
    joined_via = "direct_url"
    if await join_btn.count() > 0:
        await join_btn.first.click()
        await page.wait_for_timeout(350)
        joined_via = "detail_join_button"

        # 002 시험용 시민 로그인 시트가 뜬 경우 자동 클릭 (v3-ux '시민 1로 시작하기' 및 구 '시민' 모두 호환)
        demo_citizen = page.get_by_role("button", name="시민 1로 시작하기")
        if await demo_citizen.count() == 0:
            demo_citizen = page.get_by_role("button", name="시민")
        if await demo_citizen.count() > 0:
            await demo_citizen.first.click()
            await page.wait_for_timeout(450)
            joined_via = "002_login_sheet_demo_citizen"

        # 레거시 프로토타입 구역 선택 화면(/alerts/1/zones)으로 이동한 경우
        zone_confirm = page.get_by_role("button", name="여기는 내가 볼게요")
        if await zone_confirm.count() > 0:
            await zone_confirm.first.click()
            await page.wait_for_timeout(400)
            joined_via = "legacy_zone_join"

    if "/searching" not in page.url:
        await page.goto(session.base_url + "/alerts/1/searching", wait_until="domcontentloaded", timeout=10000)
        await page.wait_for_timeout(350)

    snap_before = await page.evaluate("() => window.__ondProbe ? window.__ondProbe.getSnapshot() : null")
    active_watches = (snap_before or {}).get("activeWatchCount", 0)
    wake_lock_active = (snap_before or {}).get("wakeLockActive", False)

    # 가상 테스트 좌표 스트림 주입 (출력/리포트에는 좌표 원문을 남기지 않음 - 헌법 III)
    base_ts = int(time.time() * 1000)
    gps_steps = [
        # 정상 보행 (~15m 간격 3회, accuracy 10m)
        {"label": "walk_1", "lat": 37.50060, "lng": 127.03640, "accuracy": 10, "timestamp": base_ts},
        {"label": "walk_2", "lat": 37.50073, "lng": 127.03640, "accuracy": 10, "timestamp": base_ts + 10_000},
        {"label": "walk_3", "lat": 37.50086, "lng": 127.03640, "accuracy": 11, "timestamp": base_ts + 20_000},
        # 오차 50m 초과 (75m -> FR-016 제외 대상)
        {"label": "bad_acc_75m", "lat": 37.50160, "lng": 127.03640, "accuracy": 75, "timestamp": base_ts + 30_000},
        # 65초 단절 후 복귀 (FR-017 새 구간 분리 대상)
        {"label": "gap_65s_split", "lat": 37.50200, "lng": 127.03720, "accuracy": 12, "timestamp": base_ts + 95_000},
        # 단절 직후 정상 이동 1점 (연쇄 잠김 없이 수용되어야 함)
        {"label": "post_gap_walk", "lat": 37.50213, "lng": 127.03720, "accuracy": 12, "timestamp": base_ts + 105_000},
        # 3초 만에 330m 점프 (~110m/s > 15m/s -> FR-017 순간 튐 제외 대상)
        {"label": "spike_110ms", "lat": 37.50510, "lng": 127.03720, "accuracy": 12, "timestamp": base_ts + 108_000},
    ]

    delivered_callbacks = 0
    for step in gps_steps:
        try:
            await session.cdp.send(
                "Emulation.setGeolocationOverride",
                {
                    "latitude": step["lat"],
                    "longitude": step["lng"],
                    "accuracy": step["accuracy"],
                },
            )
        except Exception:  # noqa: BLE001
            pass
        cnt = await page.evaluate(
            "(pt) => window.__ondProbe ? window.__ondProbe.pushSyntheticPosition(pt) : 0",
            step,
        )
        delivered_callbacks += int(cnt or 0)
        await page.wait_for_timeout(80)

    displayed_stats = await page.evaluate(
        """() => Array.from(document.querySelectorAll('.big')).map(el => el.textContent.trim())"""
    )

    results["T_B_gps_and_wakelock"] = {
        "joined_via": joined_via,
        "route": page.url.replace(session.base_url, ""),
        "activeWatchCount": active_watches,
        "wakeLockActive": wake_lock_active,
        "syntheticPointsDelivered": delivered_callbacks,
        "displayedStats": displayed_stats,
    }

    if active_watches == 0:
        findings.append(
            Finding(
                id="TRACK-GPS-WATCH-INACTIVE",
                category="TRACK",
                severity="HIGH",
                route="/alerts/1/searching",
                title="수색 진행 화면에서 실시간 GPS 감시(`navigator.geolocation.watchPosition`)가 활성화되지 않음",
                detail=(
                    f"수색 화면 진입 후 `activeWatchCount=0`이며 화면 이동 거리가 고정값(`{displayed_stats}`)입니다. "
                    "50m 오차·60초 단절·15m/s 점프 필터가 아직 단말 위치 스트림에 연결되지 않았습니다."
                ),
                evidence=results["T_B_gps_and_wakelock"],
                spec_ref="002 FR-014 ~ FR-018 (수색 중 연속 위치 수집 및 필터링)",
                suggestion="`useGeolocationWatch` composable로 `watchPosition`을 구독하고 종료·해제 시 `clearWatch`를 보장하세요.",
            )
        )

    if not wake_lock_active:
        findings.append(
            Finding(
                id="TRACK-WAKELOCK-INACTIVE",
                category="TRACK",
                severity="MEDIUM",
                route="/alerts/1/searching",
                title="수색 중 화면 꺼짐 방지(`navigator.wakeLock.request('screen')`) 미동작",
                detail="모바일 야외 수색 중 화면이 자동으로 잠기면 브라우저 백그라운드 전환으로 GPS 수집이 끊깁니다.",
                evidence={"wakeLockActive": wake_lock_active},
                spec_ref="002 quickstart R3 & research Wake Lock",
                suggestion="수색 시작 시 `navigator.wakeLock?.request('screen')`을 요청하고 `visibilitychange` 복귀 시 재획득하세요.",
            )
        )

    # ------------------------------------------------------------------
    # T-C. 전역 '수색 중' 토스트 & 하단 3탭 노출 규칙 점검 (FR-007)
    # ------------------------------------------------------------------
    await page.goto(session.base_url + "/", wait_until="domcontentloaded", timeout=10000)
    await page.wait_for_timeout(250)
    nav_tab_labels = await page.evaluate(
        """() => Array.from(document.querySelectorAll('nav.tab a')).map(a => a.textContent.trim())"""
    )
    has_active_toast = await page.evaluate(
        """() => Boolean(document.body.innerText.includes('기록 중') || document.querySelector('[class*="toast"]'))"""
    )
    results["T_C_nav_and_toast"] = {
        "homeTabLabels": nav_tab_labels,
        "activeToastVisibleOnHome": has_active_toast,
    }
    if nav_tab_labels and nav_tab_labels != ["홈", "수색 현황", "마이"]:
        findings.append(
            Finding(
                id="TRACK-TAB-STRUCTURE-DRIFT",
                category="UI",
                severity="MEDIUM",
                route="/",
                title=f"하단 탭 구성(`{nav_tab_labels}`)이 확정 스토리보드 v2 3탭(`['홈', '수색 현황', '마이']`)과 다름",
                detail="폐기된 격자 구역/4탭 구성이 남아 있거나 탭 라벨이 명세와 일치하지 않습니다.",
                evidence={"actualTabs": nav_tab_labels, "expectedTabs": ["홈", "수색 현황", "마이"]},
                spec_ref="frontend/CLAUDE.md & 002 FR-007 (하단 3탭 고정)",
                suggestion="`MobileLayout.vue` 하단 탭을 `홈(/)`, `수색 현황(/status)`, `마이(/my)` 3탭으로 갱신하세요.",
            )
        )

    # ------------------------------------------------------------------
    # T-D. 오프라인 상태에서 '수색 종료' 클릭 시 실패 안내·재시도 보호 점검 (FR-020, R4)
    # ------------------------------------------------------------------
    await page.goto(session.base_url + "/alerts/1/searching", wait_until="domcontentloaded", timeout=10000)
    await page.wait_for_timeout(250)

    page_errors_before = len(session.telemetry.page_errors)
    try:
        await session.cdp.send(
            "Network.emulateNetworkConditions",
            {
                "offline": True,
                "latency": 0,
                "downloadThroughput": 0,
                "uploadThroughput": 0,
            },
        )
        finish_btn = page.get_by_role("button", name="수색 마치기")
        if await finish_btn.count() > 0:
            await finish_btn.first.click()
            await page.wait_for_timeout(250)
            confirm_save_btn = page.get_by_role("button", name="마치고 저장하기")
            if await confirm_save_btn.count() > 0:
                await confirm_save_btn.first.click()
                await page.wait_for_timeout(450)
        else:
            legacy_finish = page.get_by_role("button", name="수색 종료")
            if await legacy_finish.count() > 0:
                await legacy_finish.first.click()
                await page.wait_for_timeout(450)
    finally:
        try:
            await session.cdp.send(
                "Network.emulateNetworkConditions",
                {
                    "offline": False,
                    "latency": 0,
                    "downloadThroughput": -1,
                    "uploadThroughput": -1,
                },
            )
        except Exception:  # noqa: BLE001
            pass

    after_offline_finish_path = page.url.replace(session.base_url, "") or "/"
    has_retry_ui = await page.evaluate(
        """() => document.body.innerText.includes('다시 저장') || document.body.innerText.includes('재시도')"""
    )
    new_page_errors = len(session.telemetry.page_errors) - page_errors_before

    results["T_D_offline_finish"] = {
        "afterClickRoute": after_offline_finish_path,
        "hasRetryButton": has_retry_ui,
        "uncaughtErrorsDuringOfflineFinish": new_page_errors,
    }
    if not has_retry_ui and after_offline_finish_path in ("/my", "/status"):
        findings.append(
            Finding(
                id="TRACK-OFFLINE-FAKE-FINISH",
                category="TRACK",
                severity="HIGH",
                route="/alerts/1/searching",
                title="오프라인 상태에서 `수색 종료` 시 실패/다시 저장 안내 없이 완료 화면으로 넘어감",
                detail=(
                    f"네트워크 오프라인 상태에서 `수색 종료`를 눌렀으나 `{after_offline_finish_path}`로 이동했고 "
                    "`다시 저장` 재시도 UI가 표시되지 않았습니다 (목 모드 오프라인 미반영 또는 예외 미처리)."
                ),
                evidence=results["T_D_offline_finish"],
                spec_ref="002 FR-020 & quickstart R4 ('성공으로 속이지 않으며 다시 저장 제공')",
                suggestion="`finishSearch` 실패(`navigator.onLine === false` 또는 `ApiError`) 시 수집만 멈추고 `다시 저장` 상태를 유지하세요.",
            )
        )

    # ------------------------------------------------------------------
    # T-E. 경보 해제(`ondongne:alert-released`) 즉시 수집 중단 & sessionStorage 큐 0건 파기 점검 (FR-021, SC-003, SC-004)
    # ------------------------------------------------------------------
    await page.goto(session.base_url + "/alerts/1/searching", wait_until="domcontentloaded", timeout=10000)
    await page.wait_for_timeout(250)

    # 미전송 큐가 있는 상황을 시뮬레이션하기 위해 테스트 키 주입 후 해제 이벤트 발송
    await page.evaluate(
        """() => {
          sessionStorage.setItem('ondongne.pendingTracks.probeTest', JSON.stringify([{ seq: 1 }]));
        }"""
    )
    req_idx_before_release = len(session.telemetry.tracked_requests)
    await page.evaluate(
        """() => {
          window.dispatchEvent(new CustomEvent('ondongne:alert-released', {
            detail: { type: 'ALERT_RELEASED', alertId: 1, releasedAt: new Date().toISOString() }
          }));
        }"""
    )
    await page.wait_for_timeout(450)

    post_release_state = await page.evaluate(
        """() => {
          const pendingKeys = Object.keys(sessionStorage).filter(k => k.startsWith('ondongne.pendingTracks.'));
          const snap = window.__ondProbe ? window.__ondProbe.getSnapshot() : {};
          return {
            route: location.pathname,
            pendingTrackKeysCount: pendingKeys.length,
            activeWatchCount: snap.activeWatchCount || 0,
            wakeLockActive: Boolean(snap.wakeLockActive),
          };
        }"""
    )
    post_release_track_posts = [
        r
        for r in session.telemetry.tracked_requests[req_idx_before_release:]
        if r["method"] == "POST" and ("/track" in r["url"] or "/tracks" in r["url"])
    ]
    post_release_state["postReleaseTrackPosts"] = len(post_release_track_posts)
    results["T_E_alert_released_purge"] = post_release_state

    if (
        post_release_state["pendingTrackKeysCount"] > 0
        or post_release_state["activeWatchCount"] > 0
        or post_release_state["postReleaseTrackPosts"] > 0
    ):
        findings.append(
            Finding(
                id="TRACK-RELEASE-PURGE-INCOMPLETE",
                category="PRIVACY",
                severity="CRITICAL",
                route="/alerts/1/searching",
                title="경보 해제 신호(`ondongne:alert-released`) 수신 후 단말 미전송 위치 큐 또는 수집 상태가 즉시 파기되지 않음",
                detail=(
                    f"해제 이벤트 발송 후 `sessionStorage` 잔여 `ondongne.pendingTracks.*` 키={post_release_state['pendingTrackKeysCount']}개, "
                    f"`activeWatchCount`={post_release_state['activeWatchCount']}, 추가 위치 POST={post_release_state['postReleaseTrackPosts']}건입니다."
                ),
                evidence=post_release_state,
                spec_ref="헌법 III ('단말은 해제를 받으면 수집·재시도를 중지하고 화면과 버퍼를 비운다') & 002 FR-021, SC-003, SC-004",
                suggestion="앱 루트에서 `ondongne:alert-released`를 구독해 `searchStore.handleAlertReleased(alertId)`가 위치 감시 중단 및 `sessionStorage` 큐 삭제를 즉시 수행하게 하세요.",
            )
        )

    return findings, {"track_scenarios": results}
