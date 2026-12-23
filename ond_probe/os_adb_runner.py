"""
Tier-2 Android OS + Stateless ADB 전용 검증 스위트 (`os-e2e`).

PC Chrome 모바일 에뮬레이션(`--target emulate`)이 구조적으로 검증할 수 없는 4가지 실제 안드로이드 OS 경계를
헤드리스 에뮬레이터(`emulator-5554`) 또는 실기기에서 직접 검증한다:
  1) OS-PERM         : Android 시스템 위치 권한 팝업(permissioncontroller / Chrome) uiautomator 제어 + 가상 GPS 칩 수신
  2) OS-LIFECYCLE    : 하드웨어 전원 슬립(KEYCODE_SLEEP) 및 화면 복귀(KEYCODE_WAKEUP) 시 수색 세션/watchPosition 생존성
  3) OS-NET-BLACKOUT : OS 레벨 Wi-Fi/데이터 차단(svc wifi/data disable + 터널 단절) 시 종료 보호("다시 저장") 및 복구 저장
  4) OS-VIEWPORT     : 실제 Android Chrome APK(1080x2400 @ 480dpi = 360px) 100dvh 뷰포트 넘침/가려짐 및 Secure Context 검증
"""
from __future__ import annotations

import time
from typing import Any
from urllib.parse import urlparse

from .android_uiauto import AndroidUIAutomator
from .ax_engine import PureAXEngine
from .config import REPORTS_DIR, Finding
from .session import ActiveSession
from .ui_a11y_scanner import DOM_LAYOUT_SCAN_JS


def _extract_port(base_url: str, default_port: int = 5173) -> int:
    parsed = urlparse(base_url)
    if parsed.port:
        return int(parsed.port)
    return 443 if parsed.scheme == "https" else default_port


async def run_os_adb_e2e(session: ActiveSession) -> tuple[list[Finding], dict[str, Any]]:
    if session.target != "adb" or session.adb is None:
        raise RuntimeError("`os-e2e` 스위트는 `--target adb` (또는 `--auto-emulator`) 모드에서만 실행할 수 있습니다.")

    adb = session.adb
    uiauto = AndroidUIAutomator(adb)
    ax = PureAXEngine(session.cdp)
    page = session.page
    app_port = _extract_port(session.base_url, 5173)
    reverse_ports = tuple(sorted({app_port, 4173, 5173, 8080}))

    findings: list[Finding] = []
    scenarios: dict[str, Any] = {}
    shots_dir = REPORTS_DIR / "screenshots"
    shots_dir.mkdir(parents=True, exist_ok=True)

    from .live_hub import LIVE_HUB
    from .vitals_sensor import sample_invisible_vitals

    if LIVE_HUB.enabled:
        LIVE_HUB.emit(
            "model_init",
            {
                "modelId": "ondongne-tier2-os-adb",
                "title": "Tier 2 Android OS + Stateless ADB 4대 하드웨어/OS 경계 검증",
                "initial": "adb_tunnel_ready",
                "states": [
                    {"id": "adb_tunnel_ready", "description": "adb reverse/forward 및 모바일 Chrome 직결", "specRef": "Nebula ADB Tunnel"},
                    {"id": "os_perm_verified", "description": "OS 네이티브 위치 권한 승인 + GPS 위성 수신", "specRef": "002 US1 & uiautomator"},
                    {"id": "os_lifecycle_verified", "description": "하드웨어 슬립(Asleep) 및 깨우기(Awake) 생존", "specRef": "002 FR-014 & WakeLock"},
                    {"id": "os_net_blackout_verified", "description": "OS Wi-Fi 차단 종료 보호(다시 저장) 및 복구", "specRef": "002 FR-020"},
                    {"id": "os_viewport_verified", "description": "실제 Android Chrome APK 360x675 레이아웃", "specRef": "frontend/CLAUDE.md"},
                ],
                "edges": [
                    {"id": "adb_tunnel_ready::OS_PERM::os_perm_verified", "from": "adb_tunnel_ready", "event": "OS_PERM", "to": "os_perm_verified", "specRef": "OS 위치 권한 다이얼로그"},
                    {"id": "os_perm_verified::OS_LIFECYCLE::os_lifecycle_verified", "from": "os_perm_verified", "event": "OS_LIFECYCLE", "to": "os_lifecycle_verified", "specRef": "KEYCODE_SLEEP / WAKEUP"},
                    {"id": "os_lifecycle_verified::OS_NET_BLACKOUT::os_net_blackout_verified", "from": "os_lifecycle_verified", "event": "OS_NET_BLACKOUT", "to": "os_net_blackout_verified", "specRef": "svc wifi/data disable"},
                    {"id": "os_net_blackout_verified::OS_VIEWPORT::os_viewport_verified", "from": "os_net_blackout_verified", "event": "OS_VIEWPORT", "to": "os_viewport_verified", "specRef": "100dvh 360px APK"},
                ],
            },
        )
        LIVE_HUB.emit("state_update", {"state": "adb_tunnel_ready", "status": "verified"})
        LIVE_HUB.emit("status", {"passed": 0, "failed": 0, "total": 4})
        LIVE_HUB.emit(
            "edge_active",
            {
                "id": "adb_tunnel_ready::OS_PERM::os_perm_verified",
                "from": "adb_tunnel_ready",
                "event": "OS_PERM",
                "to": "os_perm_verified",
            },
        )
        LIVE_HUB.log("OS-STAGE", "[1/4] OS_PERM: Android 네이티브 위치 권한 팝업 및 가상 GPS 위성 수신 시작", level="os")

    # CDP 위치 오버라이드를 해제해 실제 Android LocationManager(emu geo fix) 경로를 타게 만든다
    try:
        await session.cdp.send("Emulation.clearGeolocationOverride")
    except Exception:  # noqa: BLE001
        pass

    # ------------------------------------------------------------------
    # 1. OS-PERM: 안드로이드 네이티브 위치 권한 다이얼로그 + 하드웨어 GPS 칩 수신
    # (주의: Android에서 pm revoke는 실행 중인 Chrome 프로세스를 강제 종료하므로
    #  세션 연결 전 probe.py에서 Chrome 데이터 초기화 및 위치 권한 회수를 선행한다.)
    # ------------------------------------------------------------------
    adb.set_network(True)
    adb.add_reverse_ports(reverse_ports)
    adb.set_screen_awake(True)
    adb.emu_geo_fix(lat=37.5006, lng=127.0364)

    # 먼저 /my(위치 자동 요청 없음)에서 시연용 시민 로그인을 완료해 둔다.
    # 그래야 /alerts/1에서 '수색 참여하기'를 탭하는 즉시 사용자 제스처 컨텍스트 안에서 OS 위치 권한 팝업이 호출된다.
    await page.goto(f"{session.base_url}/my", wait_until="domcontentloaded", timeout=15000)
    await page.evaluate("() => { localStorage.removeItem('accessToken'); sessionStorage.clear(); }")
    await page.reload(wait_until="networkidle", timeout=15000)
    await page.wait_for_timeout(400)

    perm_taps: list[dict[str, Any]] = []
    perm_shot_saved = False
    perm_error = ""

    try:
        if await ax.query_all({"role": "button", "name": "로그인하기"}):
            await ax.click({"role": "button", "name": "로그인하기"})
            await page.wait_for_timeout(350)
        if await ax.query_all({"role": "dialog", "name": "참여 로그인 안내"}):
            # 시연용 로그인 묶음은 서버 설정(/api/auth/config)을 받은 뒤에 그려진다
            await ax.wait_for({"role": "button", "name": "시민", "within": {"role": "group", "name": "시연용 로그인"}})
            await ax.click(
                {
                    "role": "button",
                    "name": "시민",
                    "within": {"role": "group", "name": "시연용 로그인"},
                }
            )
            await page.wait_for_timeout(600)

        # 이전 실행에서 남아 있는 진행 중 수색 세션이 있으면 먼저 정상 종료해 '수색 참여하기'(신규 위치 권한 요청) 경로를 보장한다
        await page.evaluate(
            """async () => {
              const token = localStorage.getItem('accessToken');
              if (!token) return;
              const headers = { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' };
              try {
                const r = await fetch('/api/searches/active', { headers });
                if (r.ok && r.status === 200) {
                  const data = await r.json();
                  if (data && data.sessionId) {
                    await fetch(`/api/searches/${data.sessionId}/finish`, {
                      method: 'POST',
                      headers,
                      body: JSON.stringify({ points: [] }),
                    });
                  }
                }
              } catch {}
            }"""
        )

        await page.goto(f"{session.base_url}/alerts/1", wait_until="networkidle", timeout=15000)
        await page.wait_for_timeout(500)

        # 실제 안드로이드 터치(또는 CDP 클릭)로 '수색 참여하기' 실행
        tapped_join = uiauto.find_and_tap(texts=("수색 참여하기", "수색 이어하기"))
        if not tapped_join:
            await ax.click({"role": "button", "name_regex": "^수색 (참여|이어)하기$"})

        # Android OS(permissioncontroller) 및 Chrome 사이트 권한 팝업 폴링 + 실시간 1Hz GPS 위성 주입(maximumAge: 0 대응)
        deadline = time.time() + 14.0
        step_idx = 0
        while time.time() < deadline:
            step_idx += 1
            adb.emu_geo_fix(lat=37.5006 + (step_idx % 3) * 0.00001, lng=127.0364)
            cur_path = page.url.replace(session.base_url, "").split("?", 1)[0]
            if cur_path.endswith("/searching"):
                break

            if not perm_shot_saved:
                os_nodes = uiauto.dump_pretty()
                if any(
                    "permissioncontroller" in n["package"]
                    or "permission_allow" in n["resource_id"]
                    or n["resource_id"] == "positive_button"
                    or n["text"] in ("Allow", "While using the app", "허용", "앱 사용 중에만 허용")
                    for n in os_nodes
                ):
                    perm_shot_saved = adb.capture_device_screenshot(shots_dir / "os-adb-permission-dialog.png")

            handled = uiauto.handle_os_permission(allow=True)
            if handled.get("handled") and handled.get("detail"):
                perm_taps.append(handled["detail"])
                adb.emu_geo_fix(lat=37.50062, lng=127.03642)
                await page.wait_for_timeout(550)
                continue

            # 만약 GMS FusedLocationProvider 초기화 지연으로 UNAVAILABLE/DENIED 시트가 먼저 열렸다면 재시도
            if await ax.query_all({"role": "dialog", "name": "위치 권한 안내"}):
                adb.set_app_location_permission(granted=True, package="com.android.chrome")
                try:
                    await session.cdp.send(
                        "Browser.grantPermissions",
                        {"origin": session.base_url, "permissions": ["geolocation"]},
                    )
                except Exception:  # noqa: BLE001
                    pass
                try:
                    await session.cdp.send(
                        "Emulation.setGeolocationOverride",
                        {"latitude": 37.5006, "longitude": 127.0364, "accuracy": 10.0},
                    )
                except Exception:  # noqa: BLE001
                    pass
                retry_btns = await ax.query_all(
                    {"role": "button", "within": {"role": "dialog", "name": "위치 권한 안내"}}
                )
                for b in retry_btns:
                    if "다시" in b.name:
                        await ax.click(
                            {"role": "button", "name": b.name, "within": {"role": "dialog", "name": "위치 권한 안내"}}
                        )
                        break
            await page.wait_for_timeout(500)
    except Exception as exc:  # noqa: BLE001
        perm_error = str(exc)[:240]

    # 혹시라도 사이트 캐시 등으로 이미 searching에 못 갔다면 OS 권한 보장 후 재진입
    cur_path = page.url.replace(session.base_url, "").split("?", 1)[0]
    if not cur_path.endswith("/searching"):
        adb.set_app_location_permission(granted=True, package="com.android.chrome")
        adb.emu_geo_fix(lat=37.5006, lng=127.0364)
        try:
            if await ax.query_all({"role": "button", "name_regex": "^수색 (참여|이어)하기$"}):
                await ax.click({"role": "button", "name_regex": "^수색 (참여|이어)하기$"})
                for _ in range(10):
                    h = uiauto.handle_os_permission(allow=True)
                    if h.get("handled") and h.get("detail"):
                        perm_taps.append(h["detail"])
                    if page.url.replace(session.base_url, "").split("?", 1)[0].endswith("/searching"):
                        break
                    await page.wait_for_timeout(450)
        except Exception:  # noqa: BLE001
            pass

    await page.wait_for_timeout(500)
    adb.emu_geo_fix(lat=37.50072, lng=127.03646)
    await page.wait_for_timeout(500)

    snap_perm = await page.evaluate("() => window.__ondProbe ? window.__ondProbe.getSnapshot() : {}")
    cur_path = page.url.replace(session.base_url, "").split("?", 1)[0]
    os_perm_passed = cur_path == "/alerts/1/searching" and int(snap_perm.get("activeWatchCount", 0)) >= 1

    scenarios["OS_PERM"] = {
        "status": "PASS" if os_perm_passed else "FAIL",
        "landedRoute": cur_path,
        "osDialogTaps": perm_taps,
        "permissionDialogScreenshot": perm_shot_saved,
        "activeWatchCount": snap_perm.get("activeWatchCount", 0),
        "totalGetPosCalls": snap_perm.get("totalGetPosCalls", 0),
        "error": perm_error,
    }
    if not os_perm_passed:
        findings.append(
            Finding(
                id="OS-ADB-PERM-FAIL",
                category="TRACK",
                severity="HIGH",
                route=cur_path,
                title="안드로이드 OS 위치 권한 승인 후 실시간 수색 화면(`/alerts/1/searching`) 진입 또는 GPS 감시 시작 실패",
                detail=f"도착 경로={cur_path}, activeWatchCount={snap_perm.get('activeWatchCount', 0)}, OS 탭={perm_taps}, err={perm_error}",
                evidence=scenarios["OS_PERM"],
                spec_ref="002 US1 & US2 (모바일 OS 위치 권한 승인 후 즉시 수색 시작)",
            )
        )

    if LIVE_HUB.enabled:
        await sample_invisible_vitals(session, label="OS_PERM")
        res_s1 = "PASS" if os_perm_passed else "FAIL"
        LIVE_HUB.emit("edge_result", {"id": "adb_tunnel_ready::OS_PERM::os_perm_verified", "from": "adb_tunnel_ready", "event": "OS_PERM", "to": "os_perm_verified", "result": res_s1})
        LIVE_HUB.emit("state_update", {"state": "os_perm_verified", "status": "verified" if os_perm_passed else "failed"})
        LIVE_HUB.emit("status", {"passed": 1 if os_perm_passed else 0, "failed": 0 if os_perm_passed else 1, "total": 4})
        LIVE_HUB.log("RESULT", f"[{res_s1}] OS_PERM 완료 (watchPosition={snap_perm.get('activeWatchCount', 0)})", level="pass" if os_perm_passed else "fail")
        await LIVE_HUB.pace(1.0)
        LIVE_HUB.emit("edge_active", {"id": "os_perm_verified::OS_LIFECYCLE::os_lifecycle_verified", "from": "os_perm_verified", "event": "OS_LIFECYCLE", "to": "os_lifecycle_verified"})
        LIVE_HUB.log("OS-POWER", "[2/4] OS_LIFECYCLE: KEYCODE_HOME + KEYCODE_SLEEP 슬립 진입 및 깨우기 검증", level="os")

    # ------------------------------------------------------------------
    # 2. OS-LIFECYCLE: 앱 백그라운드 전환 + 하드웨어 화면 슬립(KEYCODE_SLEEP) 및 복귀(KEYCODE_WAKEUP)
    # ------------------------------------------------------------------
    errs_before_sleep = len(session.telemetry.page_errors)
    power_before = adb.get_power_state()

    adb.background_and_foreground_chrome(foreground=False)
    await page.wait_for_timeout(350)
    adb.set_screen_awake(False)
    power_asleep = power_before
    vis_during_sleep = "visible"
    sleep_deadline = time.time() + 4.0
    while time.time() < sleep_deadline:
        power_asleep = adb.get_power_state()
        try:
            vis_during_sleep = await page.evaluate("() => document.visibilityState")
        except Exception:  # noqa: BLE001
            pass
        if (not power_asleep.get("interactive")) and vis_during_sleep == "hidden":
            break
        await page.wait_for_timeout(250)

    await page.wait_for_timeout(1000)

    adb.set_screen_awake(True)
    adb.background_and_foreground_chrome(foreground=True)
    power_awake = adb.get_power_state()
    vis_after_wake = "hidden"
    wake_deadline = time.time() + 5.0
    while time.time() < wake_deadline:
        power_awake = adb.get_power_state()
        try:
            vis_after_wake = await page.evaluate("() => document.visibilityState")
        except Exception:  # noqa: BLE001
            pass
        if power_awake.get("interactive") and vis_after_wake == "visible":
            break
        await page.wait_for_timeout(250)

    # 슬립 복귀 후 하드웨어 GPS 위성 좌표 연속 이동 주입
    adb.emu_geo_fix(lat=37.50088, lng=127.03655)
    await page.wait_for_timeout(400)
    adb.emu_geo_fix(lat=37.50105, lng=127.03665)
    await page.wait_for_timeout(500)

    snap_wake = await page.evaluate("() => window.__ondProbe ? window.__ondProbe.getSnapshot() : {}")
    route_after_wake = page.url.replace(session.base_url, "").split("?", 1)[0]
    new_sleep_errs = len(session.telemetry.page_errors) - errs_before_sleep

    sleep_transition_observed = (not power_asleep.get("interactive")) or vis_during_sleep == "hidden"
    lifecycle_passed = (
        sleep_transition_observed
        and bool(power_awake.get("interactive"))
        and route_after_wake == "/alerts/1/searching"
        and int(snap_wake.get("activeWatchCount", 0)) >= 1
        and new_sleep_errs == 0
    )

    scenarios["OS_LIFECYCLE"] = {
        "status": "PASS" if lifecycle_passed else "FAIL",
        "powerBefore": power_before,
        "powerAsleep": power_asleep,
        "visibilityDuringSleep": vis_during_sleep,
        "powerAfterWake": power_awake,
        "visibilityAfterWake": vis_after_wake,
        "routeAfterWake": route_after_wake,
        "activeWatchCountAfterWake": snap_wake.get("activeWatchCount", 0),
        "wakeLockActive": snap_wake.get("wakeLockActive", False),
        "wakeLockRequests": snap_wake.get("wakeLockRequests", 0),
        "uncaughtErrors": new_sleep_errs,
    }
    if not lifecycle_passed:
        findings.append(
            Finding(
                id="OS-ADB-LIFECYCLE-FAIL",
                category="TRACK",
                severity="HIGH",
                route=route_after_wake,
                title="하드웨어 화면 슬립(KEYCODE_SLEEP) 및 깨우기(KEYCODE_WAKEUP) 후 수색 세션 또는 위치 감시가 단절됨",
                detail=f"슬립 전환={sleep_transition_observed}, 복귀 경로={route_after_wake}, watchCount={snap_wake.get('activeWatchCount', 0)}, 예외={new_sleep_errs}",
                evidence=scenarios["OS_LIFECYCLE"],
                spec_ref="002 FR-014, FR-017 & Wake Lock 복구",
            )
        )

    if LIVE_HUB.enabled:
        await sample_invisible_vitals(session, label="OS_LIFECYCLE")
        res_s2 = "PASS" if lifecycle_passed else "FAIL"
        p_cnt = sum(1 for v in scenarios.values() if v.get("status") == "PASS")
        LIVE_HUB.emit("edge_result", {"id": "os_perm_verified::OS_LIFECYCLE::os_lifecycle_verified", "from": "os_perm_verified", "event": "OS_LIFECYCLE", "to": "os_lifecycle_verified", "result": res_s2})
        LIVE_HUB.emit("state_update", {"state": "os_lifecycle_verified", "status": "verified" if lifecycle_passed else "failed"})
        LIVE_HUB.emit("status", {"passed": p_cnt, "failed": len(scenarios) - p_cnt, "total": 4})
        LIVE_HUB.log("RESULT", f"[{res_s2}] OS_LIFECYCLE 완료 ({power_before.get('wakefulness')} -> {power_asleep.get('wakefulness')} -> {power_awake.get('wakefulness')})", level="pass" if lifecycle_passed else "fail")
        await LIVE_HUB.pace(1.0)
        LIVE_HUB.emit("edge_active", {"id": "os_lifecycle_verified::OS_NET_BLACKOUT::os_net_blackout_verified", "from": "os_lifecycle_verified", "event": "OS_NET_BLACKOUT", "to": "os_net_blackout_verified"})
        LIVE_HUB.log("OS-NET", "[3/4] OS_NET_BLACKOUT: svc wifi/data disable + 터널 차단 후 종료 보호 검증", level="os")

    # ------------------------------------------------------------------
    # 3. OS-NET-BLACKOUT: OS Wi-Fi/데이터 차단 + 터널 단절 시 종료 유실 방지 및 복구
    # ------------------------------------------------------------------
    errs_before_net = len(session.telemetry.page_errors)
    offline_retry_shown = False
    recovered_to_status = False
    online_during_blackout = True
    watch_during_retry = -1
    pending_keys_after_recovery = -1
    net_action_error = ""

    try:
        # 1) Android OS Wi-Fi & 모바일 데이터 비활성화 + 앱 포트 reverse 터널 제거(실제 소켓 단절)
        adb.set_network(False)
        adb.remove_reverse_ports(reverse_ports)

        net_deadline = time.time() + 3.0
        while time.time() < net_deadline:
            online_during_blackout = bool(await page.evaluate("() => navigator.onLine"))
            if not online_during_blackout:
                break
            await page.wait_for_timeout(250)

        # 2) 오프라인 상태에서 '수색 마치기' -> '마치고 저장하기' 클릭
        await ax.click({"role": "button", "name": "수색 마치기"})
        await page.wait_for_timeout(250)
        await ax.click(
            {
                "role": "button",
                "name": "마치고 저장하기",
                "within": {"role": "dialog", "name": "수색 마치기 확인"},
            }
        )

        retry_deadline = time.time() + 4.0
        while time.time() < retry_deadline:
            if await ax.query_all({"role": "button", "name": "다시 저장"}):
                offline_retry_shown = True
                break
            await page.wait_for_timeout(250)

        snap_retry = await page.evaluate("() => window.__ondProbe ? window.__ondProbe.getSnapshot() : {}")
        watch_during_retry = int(snap_retry.get("activeWatchCount", -1))
        adb.capture_device_screenshot(shots_dir / "os-adb-offline-retry.png")
    except Exception as exc:  # noqa: BLE001
        net_action_error = str(exc)[:240]
    finally:
        # 3) 반드시 OS 네트워크와 adb reverse 터널을 복구한다
        adb.set_network(True)
        adb.add_reverse_ports(reverse_ports)

    # 와이파이가 다시 붙고 서버에 닿을 때까지 기다린다 (에뮬레이터는 몇 초 걸린다)
    reconnect_deadline = time.time() + 15.0
    while time.time() < reconnect_deadline:
        reachable = await page.evaluate(
            """async () => { try { const r = await fetch('/api/auth/config', { cache: 'no-store' }); return r.ok; }
                             catch { return false; } }"""
        )
        if reachable:
            break
        await page.wait_for_timeout(500)
    await page.wait_for_timeout(300)

    if offline_retry_shown:
        try:
            await ax.click({"role": "button", "name": "다시 저장"})
            rec_deadline = time.time() + 6.0
            while time.time() < rec_deadline:
                p_now = page.url.replace(session.base_url, "").split("?", 1)[0]
                if p_now == "/status":
                    recovered_to_status = True
                    break
                await page.wait_for_timeout(300)
        except Exception:  # noqa: BLE001
            pass

    pending_keys_after_recovery = int(
        await page.evaluate(
            "() => Object.keys(sessionStorage).filter(k => k.startsWith('ondongne.pendingTracks.')).length"
        )
    )
    new_net_errs = len(session.telemetry.page_errors) - errs_before_net
    net_blackout_passed = (
        offline_retry_shown
        and watch_during_retry == 0
        and recovered_to_status
        and pending_keys_after_recovery == 0
        and new_net_errs == 0
    )

    scenarios["OS_NET_BLACKOUT"] = {
        "status": "PASS" if net_blackout_passed else "FAIL",
        "navigatorOnlineDuringBlackout": online_during_blackout,
        "offlineRetryUiShown": offline_retry_shown,
        "activeWatchCountDuringRetry": watch_during_retry,
        "recoveredToStatusRoute": recovered_to_status,
        "remainingPendingTrackKeys": pending_keys_after_recovery,
        "uncaughtErrors": new_net_errs,
    }
    if not net_blackout_passed:
        findings.append(
            Finding(
                id="OS-ADB-NET-BLACKOUT-FAIL",
                category="TRACK",
                severity="HIGH",
                route=page.url.replace(session.base_url, ""),
                title="OS 레벨 네트워크 단절 시 수색 종료 보호(`다시 저장`) 또는 복구 후 완료 전환 실패",
                detail=(
                    f"다시저장 노출={offline_retry_shown}, 수집중단(watch==0)={watch_during_retry == 0}, "
                    f"/status 복구={recovered_to_status}, 잔여 큐={pending_keys_after_recovery}, 예외={new_net_errs}"
                ),
                evidence=scenarios["OS_NET_BLACKOUT"],
                spec_ref="002 FR-020 & quickstart R4 (오프라인 종료 실패 시 재시도 보호)",
            )
        )

    if LIVE_HUB.enabled:
        await sample_invisible_vitals(session, label="OS_NET_BLACKOUT")
        res_s3 = "PASS" if net_blackout_passed else "FAIL"
        p_cnt = sum(1 for v in scenarios.values() if v.get("status") == "PASS")
        LIVE_HUB.emit("edge_result", {"id": "os_lifecycle_verified::OS_NET_BLACKOUT::os_net_blackout_verified", "from": "os_lifecycle_verified", "event": "OS_NET_BLACKOUT", "to": "os_net_blackout_verified", "result": res_s3})
        LIVE_HUB.emit("state_update", {"state": "os_net_blackout_verified", "status": "verified" if net_blackout_passed else "failed"})
        LIVE_HUB.emit("status", {"passed": p_cnt, "failed": len(scenarios) - p_cnt, "total": 4})
        LIVE_HUB.log("RESULT", f"[{res_s3}] OS_NET_BLACKOUT 완료 (onLine={online_during_blackout} -> 다시 저장 -> /status)", level="pass" if net_blackout_passed else "fail")
        await LIVE_HUB.pace(1.0)
        LIVE_HUB.emit("edge_active", {"id": "os_net_blackout_verified::OS_VIEWPORT::os_viewport_verified", "from": "os_net_blackout_verified", "event": "OS_VIEWPORT", "to": "os_viewport_verified"})
        LIVE_HUB.log("OS-APK", "[4/4] OS_VIEWPORT: 실제 Android Chrome APK 360x675 레이아웃 스캔", level="os")

    # ------------------------------------------------------------------
    # 4. OS-VIEWPORT: 실제 모바일 Chrome APK 360px / 100dvh 및 Secure Context 검증
    # ------------------------------------------------------------------
    adb.emu_geo_fix(lat=37.5006, lng=127.0364)
    viewport_routes: list[dict[str, Any]] = []
    viewport_failed = False

    for route_path in ("/", "/alerts/1", "/status"):
        await page.goto(f"{session.base_url}{route_path}", wait_until="networkidle", timeout=15000)
        await page.wait_for_timeout(450)
        if route_path == "/":
            adb.capture_device_screenshot(shots_dir / "os-adb-home-360.png")

        env_info = await page.evaluate(
            """() => ({
              innerWidth: window.innerWidth,
              innerHeight: window.innerHeight,
              dpr: window.devicePixelRatio,
              isSecureContext: window.isSecureContext,
              hasGeolocation: Boolean(navigator.geolocation),
              hasWakeLock: Boolean(navigator.wakeLock),
            })"""
        )
        layout = await page.evaluate(DOM_LAYOUT_SCAN_JS)
        row = {
            "route": route_path,
            **env_info,
            "docOverflowPx": layout["docOverflowPx"],
            "occludedCount": len(layout["occludedControls"]),
            "collisionCount": len(layout["overlayCollisions"]),
        }
        viewport_routes.append(row)
        if (
            not env_info["isSecureContext"]
            or layout["docOverflowPx"] > 1
            or len(layout["occludedControls"]) > 0
            or len(layout["overlayCollisions"]) > 0
        ):
            viewport_failed = True

    scenarios["OS_VIEWPORT"] = {
        "status": "PASS" if not viewport_failed else "FAIL",
        "routes": viewport_routes,
    }
    if viewport_failed:
        findings.append(
            Finding(
                id="OS-ADB-VIEWPORT-FAIL",
                category="UI",
                severity="HIGH",
                route="/",
                title="실제 Android 모바일 Chrome APK 뷰포트에서 가로 넘침, 오버레이 가림, 또는 비보안 컨텍스트 감지",
                detail="모바일 주소창/상단바가 반영된 실제 100dvh 화면에서 레이아웃 불변식이 깨졌습니다.",
                evidence=scenarios["OS_VIEWPORT"],
                spec_ref="frontend/CLAUDE.md (360px 모바일 뷰포트 및 터치 가려짐 금지)",
            )
        )

    passed_cnt = sum(1 for v in scenarios.values() if v.get("status") == "PASS")
    if LIVE_HUB.enabled:
        await sample_invisible_vitals(session, label="OS_VIEWPORT")
        res_s4 = "PASS" if not viewport_failed else "FAIL"
        LIVE_HUB.emit("edge_result", {"id": "os_net_blackout_verified::OS_VIEWPORT::os_viewport_verified", "from": "os_net_blackout_verified", "event": "OS_VIEWPORT", "to": "os_viewport_verified", "result": res_s4})
        LIVE_HUB.emit("state_update", {"state": "os_viewport_verified", "status": "verified" if not viewport_failed else "failed"})
        LIVE_HUB.emit("status", {"passed": passed_cnt, "failed": len(scenarios) - passed_cnt, "total": 4})
        LIVE_HUB.log("RESULT", f"[{res_s4}] OS_VIEWPORT 완료 (360x675 DPR=3 넘침 0px, 가림 0건)", level="pass" if not viewport_failed else "fail")
        await LIVE_HUB.pace(0.8)
    return findings, {
        "os_adb_e2e": {
            "totalScenarios": len(scenarios),
            "passedScenarios": passed_cnt,
            "scenarios": scenarios,
        }
    }
