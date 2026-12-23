#!/usr/bin/env python
"""
ON동네 PWA 2-Tier 하이브리드(CDP + Stateless ADB / Headless Emulator) 진단 CLI.

  - Tier 1 (Fast Gate, `--target emulate`): PC Chrome CDP 360x800 에뮬레이션 (0.4s 기동, adb 0개)
    -> Pure-AXTree 선언형 상태 머신(MBT 001/002), 스모크, 접근성, 성능 상시 검증
  - Tier 2 (OS Gate, `--target adb --auto-emulator --cleanup-adb`): 헤드리스 Android Emulator + Stateless ADB
    -> OS 위치 권한 팝업(uiautomator), 하드웨어 슬립/깨우기, OS Wi-Fi/터널 단절 복구, 실제 모바일 Chrome APK 100dvh 검증 후 백그라운드 프로세스 0개로 정리
"""
from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path
import asyncio
import json
import sys
from typing import Any

from ond_probe.adb_bridge import AdbBridge, find_adb_binary
from ond_probe.android_uiauto import AndroidUIAutomator
from ond_probe.ax_engine import PureAXEngine
from ond_probe.config import BACKEND_DIR, DEVICE_PROFILES, FRONTEND_DIR, PROBE_ROOT, SEVERITY_ORDER, Finding
from ond_probe.emulator_manager import (
    DEFAULT_AVD_NAME,
    ManagedAndroidEmulator,
    find_emulator_binary,
    list_avds,
)
from ond_probe.live_hub import LIVE_HUB, LiveDashboardServer
from ond_probe.mbt_explorer import run_mbt_exploration
from ond_probe.mbt_runner import DeclarativeMBTRunner
from ond_probe.os_adb_runner import run_os_adb_e2e
from ond_probe.perf_pwa_profiler import run_perf_pwa_audit
from ond_probe.reporter import save_report
from ond_probe.session import ManagedFrontendServer, is_url_reachable, open_probe_session
from ond_probe.smoke_runner import run_smoke_check
from ond_probe.track_simulator import run_track_simulation
from ond_probe.ui_a11y_scanner import run_ui_a11y_scan

MODEL_ALIASES: dict[str, str] = {
    "001": "models/001-citizen-alert.json",
    "002": "models/002-search-lifecycle.json",
    "003": "models/003-public-alert-sync.json",
    "004": "models/004-density-report.json",
    "005": "models/005-release-purge.json",
    "006": "models/006-glb-mannequin.json",
}


def _configure_utf8_stdout() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:  # noqa: BLE001
                pass


def cmd_doctor(args: argparse.Namespace) -> int:
    import os
    from pathlib import Path
    import subprocess

    from ond_probe.platform_util import INSTALL_ADB_HINT, INSTALL_EMULATOR_HINT

    print("=== ON동네 PWA Probe 2-Tier 환경 점검 (Doctor) ===")
    print(f"1. Frontend 경로      : {FRONTEND_DIR} (exists={FRONTEND_DIR.is_dir()})")
    print(f"   - node_modules     : {(FRONTEND_DIR / 'node_modules' / '.bin' / ('vite.cmd' if os.name == 'nt' else 'vite')).is_file()}")
    fe_env = FRONTEND_DIR / ".env.local"
    print(f"   - .env.local       : {fe_env.is_file()} (VITE_USE_MOCK=false, VITE_KAKAO_JS_KEY 필요)")

    print(f"2. Backend 경로       : {BACKEND_DIR} (exists={BACKEND_DIR.is_dir()})")
    be_env = BACKEND_DIR / ".env"
    print(f"   - .env             : {be_env.is_file()}")

    java_home = os.environ.get("JAVA_HOME", "")
    jdk21_fallback = Path.home() / ".jdks" / "ms-21.0.12.1"
    java_ver = subprocess.run(["java", "-version"], capture_output=True, text=True, check=False)
    first_java_line = ((java_ver.stderr or java_ver.stdout).splitlines() or ["미확인"])[0]
    print(f"3. Java (기본 PATH)   : {first_java_line} (JAVA_HOME={java_home or '미설정'})")
    if "1.8." in first_java_line and jdk21_fallback.is_dir():
        print(f"   [!] 주의: 기본 java가 1.8입니다! Spring Boot 4 실행 전 `$env:JAVA_HOME = '{jdk21_fallback}'` 설정이 필요합니다.")

    docker_check = subprocess.run(["docker", "info"], capture_output=True, text=True, check=False)
    print(f"4. Docker 엔진 실행중 : {docker_check.returncode == 0} (로컬 PostgreSQL 16 구동용)")

    print(f"5. 대상 URL 연결 상태 : {args.url} (reachable={is_url_reachable(args.url)})")

    adb_bin = find_adb_binary()
    print(f"6. ADB 브리지         : {adb_bin or f'미설치 ({INSTALL_ADB_HINT})'}")
    if adb_bin:
        bridge = AdbBridge(adb_path=adb_bin, serial=args.serial)
        devices = bridge.list_devices()
        if not devices:
            print("   - 연결된 기기      : 없음 (평소 Tier 1 `--target emulate`는 기기/ADB 없이 실행)")
        else:
            for d in devices:
                print(f"   - 연결된 기기      : serial={d.serial} state={d.state} model={d.model}")
        if args.cleanup_adb:
            bridge.kill_server()

    emu_bin = find_emulator_binary()
    avds = list_avds() if emu_bin else []
    print(f"7. 포터블 에뮬레이터  : {emu_bin or f'미설치 ({INSTALL_EMULATOR_HINT})'}")
    print(f"   - 설치된 AVD 목록  : {avds or '없음'}")

    if args.target == "adb" and not adb_bin:
        print(f"[!] `--target adb`를 쓰려면 먼저 {INSTALL_EMULATOR_HINT}를 실행하세요.")
        return 1
    return 0


def cmd_emulator_up(args: argparse.Namespace) -> int:
    emu = ManagedAndroidEmulator(avd_name=args.avd, headless=not args.headed)
    print(f"[*] 안드로이드 에뮬레이터(`{args.avd}`, headless={not args.headed}) 부팅 및 OS 환경 초기화 중...")
    serial = emu.ensure_running()
    print(f"[OK] 에뮬레이터 준비 완료: serial={serial}")
    return 0


def cmd_emulator_down(args: argparse.Namespace) -> int:
    adb_bin = find_adb_binary()
    if not adb_bin:
        print("[*] 설치된 adb가 없어 종료할 에뮬레이터가 없습니다.")
        return 0
    bridge = AdbBridge(adb_path=adb_bin, serial=args.serial)
    for d in bridge.list_devices():
        if d.serial.startswith("emulator-"):
            print(f"[*] 에뮬레이터 종료 요청: {d.serial}")
            bridge._run(["emu", "kill"], serial=d.serial, timeout=8.0)
    bridge.kill_server()
    print("[OK] 에뮬레이터 및 백그라운드 adb 데몬을 모두 정리했습니다.")
    return 0


def cmd_adb_setup(args: argparse.Namespace) -> int:
    bridge = AdbBridge(serial=args.serial)
    info = bridge.setup_pwa_tunnel(open_url=args.url)
    dev = info["device"]
    print(f"[OK] 안드로이드 기기/에뮬레이터 연결 완료: {dev.serial} ({dev.model})")
    print(f"  - adb reverse 포트 (Secure Context 활성화): {info['reversed_ports']}")
    print(f"  - Chrome DevTools 소켓 포워딩: {info['cdp_endpoint']} -> @{info['devtools_socket']}")
    print(f"  - 모바일 브라우저: {info['browser_version'].get('Browser', '')}")
    print("\n이제 안드로이드 Chrome에서 HTTPS 배포 전에도 `http://localhost:5173`의 GPS, WakeLock, ServiceWorker가 동작합니다!")
    return 0


def cmd_adb_ui(args: argparse.Namespace) -> int:
    bridge = AdbBridge(serial=args.serial)
    uiauto = AndroidUIAutomator(bridge)
    if args.allow_perm:
        res = uiauto.handle_os_permission(allow=True)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.deny_perm:
        res = uiauto.handle_os_permission(allow=False)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.tap_text:
        res = uiauto.find_and_tap(text_contains=args.tap_text)
        print(json.dumps({"tapped": res}, ensure_ascii=False, indent=2))
        return 0 if res else 1
    nodes = uiauto.dump_pretty()
    print(json.dumps({"count": len(nodes), "nodes": nodes}, ensure_ascii=False, indent=2))
    return 0


async def _cmd_ax_dump(args: argparse.Namespace) -> int:
    server_mode = "preview" if getattr(args, "preview", False) else "dev"
    default_port = 4173 if server_mode == "preview" else 5173
    target_url = args.url or f"http://localhost:{default_port}"
    managed_server: ManagedFrontendServer | None = None
    managed_emu: ManagedAndroidEmulator | None = None

    effective_target = "adb" if args.auto_emulator else args.target
    effective_serial = args.serial

    if not is_url_reachable(target_url) and not args.no_auto_server:
        managed_server = ManagedFrontendServer(FRONTEND_DIR, mode=server_mode, port=default_port)
        target_url = managed_server.ensure_running(target_url)
    try:
        if args.auto_emulator:
            managed_emu = ManagedAndroidEmulator(avd_name=args.avd, headless=not args.headed)
            effective_serial = managed_emu.ensure_running()
        async with open_probe_session(
            base_url=target_url,
            target=effective_target,
            profile_name=args.profile,
            headless=not args.headed,
            adb_serial=effective_serial,
        ) as session:
            route = args.route if args.route.startswith("/") else f"/{args.route}"
            await session.page.goto(f"{session.base_url}{route}", wait_until="networkidle", timeout=15000)
            await session.page.wait_for_timeout(350)
            ax = PureAXEngine(session.cdp)
            dumped = await ax.dump_pretty(interactive_only=args.interactive_only)
            print(json.dumps({"url": session.page.url, "count": len(dumped), "ax_nodes": dumped}, ensure_ascii=False, indent=2))
    finally:
        if managed_emu:
            managed_emu.stop(kill_adb_server=args.cleanup_adb)
        elif args.cleanup_adb and effective_target == "adb":
            AdbBridge().kill_server()
        if managed_server:
            managed_server.stop()
    return 0


def _resolve_model_path(spec: str) -> Any:
    rel = MODEL_ALIASES.get(spec, spec)
    p = (PROBE_ROOT / rel) if not (PROBE_ROOT / rel).is_absolute() else (PROBE_ROOT / rel)
    if p.is_file():
        return p
    direct = PROBE_ROOT.parent / spec
    if direct.is_file():
        return direct
    from pathlib import Path

    cand = Path(spec)
    if cand.is_file():
        return cand
    raise FileNotFoundError(f"상태 머신 모델 파일을 찾을 수 없습니다: {spec} (사용 가능 별칭: {list(MODEL_ALIASES.keys())})")


async def _run_goal(session, args: argparse.Namespace) -> tuple[list[Finding], dict[str, Any]]:
    from ond_probe.nl_agent import NaturalLanguageAgentRunner
    from ond_probe.replay_recorder import FailureReplayRecorder

    recorder = FailureReplayRecorder()
    path = args.save_model or PROBE_ROOT / "models" / f"nl-{datetime.now():%Y%m%d-%H%M%S-%f}.json"
    result = await NaturalLanguageAgentRunner(session, recorder=recorder).run(
        args.goal, max_steps=args.max_steps, interactive_wait_sec=30 if LIVE_HUB.enabled else 0,
        save_model_path=path,
    )
    result.pop("model")
    findings = []
    if result["savedModelPath"]:
        message = f"모델 저장 완료: {path}"
    else:
        message = "목표 미완료 또는 재생 가능한 전이 없음"
        if result["lintErrors"]:
            message = "생성 모델 린트 실패"
        findings.append(Finding("NL-INCOMPLETE", "MBT", "HIGH", session.page.url, message, result["goal"]))
        try:
            replay = await recorder.save_failure_bundle(
                session, model_id=result["modelId"], edge_or_step="nl", error_detail=message, findings=findings,
            )
            result["replays"] = [{key: replay[key] for key in ("htmlRelPath", "gifRelPath", "frameCount")}]
            if LIVE_HUB.enabled:
                LIVE_HUB.emit("replay", result["replays"][0])
        except Exception as exc:
            result["diagnosticErrors"] = [str(exc)]
    summary = (f"목표 {result['milestonesDone']}/{result['milestonesTotal']} · "
               f"자동 {result['agentSteps']}회 · 사람 {result['humanSteps']}회 · {message}")
    print(summary)
    if LIVE_HUB.enabled:
        LIVE_HUB.log("NL", summary, level="fail" if findings else "info")
        LIVE_HUB.emit("status", {"passed": int(not findings), "failed": int(bool(findings)), "total": 1})
    return findings, result


async def _run_suites(args: argparse.Namespace) -> int:
    suite = args.command
    server_mode = "preview" if getattr(args, "preview", False) else "dev"
    default_port = 4173 if server_mode == "preview" else 5173
    target_url = args.url or f"http://localhost:{default_port}"

    effective_target = "adb" if (args.auto_emulator or suite == "os-e2e") else args.target
    effective_serial = args.serial

    managed_server: ManagedFrontendServer | None = None
    managed_emu: ManagedAndroidEmulator | None = None

    if not is_url_reachable(target_url) and not args.no_auto_server:
        print(f"[*] `{target_url}` 서버가 꺼져 있어 로컬 frontend({server_mode}) 서버를 자동 기동합니다...")
        managed_server = ManagedFrontendServer(FRONTEND_DIR, mode=server_mode, port=default_port)
        target_url = managed_server.ensure_running(target_url)

    all_findings: list[Finding] = []
    all_metrics: dict[str, Any] = {}
    mermaid_graph = ""
    session_meta: dict[str, Any] = {}

    try:
        if LIVE_HUB.enabled:
            suite_label = f"{suite} ({getattr(args, 'model_spec', '')})" if suite == "model" else suite
            LIVE_HUB.emit(
                "status",
                {
                    "running": True,
                    "suite": suite_label,
                    "target": effective_target,
                    "device": f"Android Emulator ({args.avd})" if effective_target == "adb" else DEVICE_PROFILES.get(args.profile, {}).get("label", args.profile),
                    "passed": 0,
                    "failed": 0,
                    "total": 0,
                },
            )
            LIVE_HUB.log("START", f"주행 시작: suite={suite} target={effective_target} url={target_url}")

        if args.auto_emulator:
            print(f"[*] [Tier 2] 포터블 헤드리스 에뮬레이터(`{args.avd}`) 기동 및 ADB 브리지 준비 중...")
            if LIVE_HUB.enabled:
                LIVE_HUB.log("EMULATOR", f"포터블 Android 14 에뮬레이터(`{args.avd}`) 부팅 중...", level="os")
            managed_emu = ManagedAndroidEmulator(avd_name=args.avd, headless=not args.headed)
            effective_serial = managed_emu.ensure_running()
            print(f"[OK] 에뮬레이터 부팅 완료: {effective_serial}")
            if LIVE_HUB.enabled:
                LIVE_HUB.log("EMULATOR", f"에뮬레이터 부팅 및 ADB 연결 완료: {effective_serial}", level="os")

        if suite == "os-e2e" and effective_target == "adb":
            # CDP 세션을 열기 전에 pm clear로 Chrome 사이트 캐시와 런타임 권한을 초기(prompt) 상태로 되돌린다.
            # (pm revoke를 별도 호출하면 USER_SET 거부 플래그가 남아 팝업 없이 즉시 거부될 수 있으므로 pm clear만 수행)
            pre_adb = AdbBridge(serial=effective_serial)
            pre_adb.reset_chrome_app_data("com.android.chrome")

        async with open_probe_session(
            base_url=target_url,
            target=effective_target,
            profile_name=args.profile,
            headless=not args.headed,
            adb_serial=effective_serial,
            grant_geolocation=(suite != "os-e2e"),
        ) as session:
            session_meta = {"base_url": target_url, **session.device_meta}
            print(f"[*] 세션 시작: mode={session.target} url={target_url} ({session.device_meta})")
            if LIVE_HUB.enabled:
                dev_label = (
                    f"{session.device_meta.get('serial', 'adb')} ({session.device_meta.get('model', 'Android')})"
                    if session.target == "adb"
                    else str(session.device_meta.get("profile", args.profile))
                )
                LIVE_HUB.emit("status", {"device": dev_label})
                await LIVE_HUB.start_session_stream(session)

            if suite == "nl":
                findings, all_metrics["nl_agent"] = await _run_goal(session, args)
                all_findings.extend(findings)

            if suite == "smoke":
                print("[Stage 0: Smoke] 현재 활성 라우트 생존성, 런타임 예외, 360px 넘침/가림 빠른 점검 중...")
                f_sm, m_sm = await run_smoke_check(session)
                all_findings.extend(f_sm)
                all_metrics.update(m_sm)

            if suite == "model":
                model_path = _resolve_model_path(args.model_spec)
                print(f"[CAKE Pure-AXTree MBT] 선언형 상태 머신(`{model_path.name}`) 그래프 엣지 커버리지 실행 중...")
                runner = DeclarativeMBTRunner(session)
                f_mod, m_mod, mermaid_graph = await runner.run_model_file(model_path)
                all_findings.extend(f_mod)
                all_metrics.update(m_mod)

            if suite == "models-all":
                runner = DeclarativeMBTRunner(session)
                models_summary: list[dict[str, Any]] = []
                for alias in sorted(MODEL_ALIASES.keys()):
                    model_path = _resolve_model_path(alias)
                    print(f"[CAKE MBT {alias}] `{model_path.name}` 실행 중...")
                    f_mod, m_mod, m_graph = await runner.run_model_file(model_path)
                    all_findings.extend(f_mod)
                    mm_info = m_mod.get("mbt_model", {})
                    models_summary.append(mm_info)
                    mermaid_graph = m_graph
                all_metrics["mbt_models_all"] = models_summary

            if suite == "mr-001":
                print("[MR-001 Pure-AXTree MBT] `models/001-citizen-alert.json` 선언형 상태 머신 + API 쿼리 계약 검증 중...")
                runner = DeclarativeMBTRunner(session)
                f_mod, m_mod, mermaid_graph = await runner.run_model_file(_resolve_model_path("001"))
                all_findings.extend(f_mod)
                all_metrics.update(m_mod)
                api_q = await session.page.evaluate(
                    """async () => {
                      try {
                        const r5 = await fetch('/api/alerts?lat=37.5006&lng=127.0364&radiusKm=5');
                        const rBad = await fetch('/api/alerts?lat=37.5006&lng=127.0364&radiusKm=99');
                        const rHalf = await fetch('/api/alerts?lat=37.5006');
                        return { radius5: r5.status, invalidRadius99: rBad.status, singleLat: rHalf.status };
                      } catch { return {}; }
                    }"""
                )
                all_metrics["mr001_api_query_validation"] = api_q
                if api_q and (api_q.get("invalidRadius99") not in (0, 400) or api_q.get("singleLat") not in (0, 400)):
                    all_findings.append(
                        Finding(
                            id="MR001-API-QUERY-400",
                            category="UI",
                            severity="MEDIUM",
                            route="/api/alerts",
                            title="잘못된 `radiusKm` 또는 단독 `lat` 쿼리에 대해 `400`을 반환하지 않음",
                            detail=f"응답 코드: {api_q}",
                            spec_ref="001 FR-014 & contracts/alerts.md",
                        )
                    )

            if suite == "os-e2e":
                print("[Tier 2: Android OS + Stateless ADB] OS 위치 권한, 화면 슬립/깨우기, Wi-Fi 단절 복구, 모바일 Chrome APK 360px 검증 중...")
                f_os, m_os = await run_os_adb_e2e(session)
                all_findings.extend(f_os)
                all_metrics.update(m_os)

            if suite in ("ui", "all"):
                print("[1/4] 360px 모바일 UI, 44px 터치, 오버레이 겹침, CDP 접근성 트리 스캔 중...")
                f_ui, m_ui = await run_ui_a11y_scan(session)
                all_findings.extend(f_ui)
                all_metrics.update(m_ui)

            if suite in ("track", "all"):
                print("[2/4] 002 수색 GPS 스트림, Wake Lock, 오프라인 종료, 해제(원기록 파기) 시뮬레이션 중...")
                f_tr, m_tr = await run_track_simulation(session)
                all_findings.extend(f_tr)
                all_metrics.update(m_tr)

            if suite in ("perf", "all"):
                print("[3/4] 모바일 4x CPU 성능(LCP/CLS/TBT), Three.js 루프/누수, PWA/Workbox 감사 중...")
                f_pf, m_pf = await run_perf_pwa_audit(session, cpu_throttle_rate=args.cpu_throttle)
                all_findings.extend(f_pf)
                all_metrics.update(m_pf)

            if suite in ("explore", "all"):
                print("[4/4] Cake식 CDP 접근성 트리 상태 전이(MBT) 탐색 퍼징 중...")
                f_mb, m_mb, mermaid_graph = await run_mbt_exploration(session, max_steps=args.max_steps)
                all_findings.extend(f_mb)
                all_metrics.update(m_mb)

            all_findings.extend(session.telemetry.to_findings())
            if LIVE_HUB.enabled:
                await LIVE_HUB.stop_session_stream()
    finally:
        if LIVE_HUB.enabled:
            await LIVE_HUB.stop_session_stream()
        if managed_emu:
            print(f"[*] 에뮬레이터 종료 중 (cleanup_adb={args.cleanup_adb})...")
            if LIVE_HUB.enabled:
                LIVE_HUB.log("CLEANUP", "에뮬레이터 및 백그라운드 adb 데몬 정리 중...", level="os")
            managed_emu.stop(kill_adb_server=args.cleanup_adb)
        elif args.cleanup_adb and effective_target == "adb":
            AdbBridge().kill_server()
        if managed_server:
            managed_server.stop()
        if LIVE_HUB.enabled:
            LIVE_HUB.emit("status", {"running": False})
            LIVE_HUB.log("DONE", f"주행 완료 (이슈 {len(all_findings)}건)")

    dedup: dict[str, Finding] = {}
    for f in all_findings:
        if f.id not in dedup:
            dedup[f.id] = f
    final_findings = sorted(
        dedup.values(),
        key=lambda x: (SEVERITY_ORDER.get(x.severity, 99), x.category, x.id),
    )

    md_path, json_path = save_report(
        findings=final_findings,
        metrics=all_metrics,
        meta=session_meta,
        mermaid_graph=mermaid_graph,
    )

    if args.json:
        print(json_path.read_text(encoding="utf-8"))
    else:
        counts = {s: 0 for s in SEVERITY_ORDER}
        for f in final_findings:
            counts[f.severity] = counts.get(f.severity, 0) + 1
        print("\n=== 진단 완료 요약 ===")
        print(
            f"CRITICAL={counts['CRITICAL']} | HIGH={counts['HIGH']} | "
            f"MEDIUM={counts['MEDIUM']} | LOW={counts['LOW']} | INFO={counts['INFO']}"
        )
        mm = all_metrics.get("mbt_model")
        if mm:
            rc = mm.get("resultCounts", {})
            print(
                f"전이 {mm.get('totalTransitions')}개: "
                + " | ".join(f"{k}={rc.get(k, 0)}" for k in ("PASS", "FAIL", "PENDING", "ERROR", "FLAKY", "BLOCKED"))
                + f" (상태 {mm.get('verifiedStates')}/{mm.get('totalStates')} 확인, 초기화 {mm.get('resets')}회)"
            )
            for tr in mm.get("transitions", []):
                print(f"    {tr['result']:7s} {tr['from']} --({tr['event']})--> {tr['to']}")
        ma = all_metrics.get("mbt_models_all")
        if ma:
            print(f"전체 명세 상태 머신 {len(ma)}종 요약:")
            for item in ma:
                rc = item.get("resultCounts", {})
                print(
                    f"  - {item.get('modelId')}: 전이 {item.get('passedTransitions')}/{item.get('totalTransitions')} PASS "
                    f"(FAIL={rc.get('FAIL', 0)}, ERROR={rc.get('ERROR', 0)}, BLOCKED={rc.get('BLOCKED', 0)}, "
                    f"상태 {item.get('verifiedStates')}/{item.get('totalStates')})"
                )
        oe = all_metrics.get("os_adb_e2e")
        if oe:
            print(f"OS-ADB 시나리오 {oe.get('passedScenarios')}/{oe.get('totalScenarios')} 통과:")
            for sc_name, sc_val in (oe.get("scenarios") or {}).items():
                print(f"    {sc_val.get('status', 'FAIL'):7s} {sc_name}")
        for f in final_findings:
            if f.severity == "INFO" and not args.verbose:
                continue
            print(f"  - [{f.severity:8s}] [{f.category:7s}] {f.id}: {f.title} ({f.route})")
        print(f"\n- Markdown 리포트: {md_path}")
        print(f"- JSON 리포트    : {json_path}")

    if suite == "nl" and final_findings:
        return 1
    return 1 if any(f.severity == "CRITICAL" for f in final_findings) and args.fail_on_critical else 0


async def _cmd_live(args: argparse.Namespace) -> int:
    import webbrowser

    LIVE_HUB.step_delay_ms = max(0, int(args.step_delay))
    LIVE_HUB.last_status["stepDelayMs"] = LIVE_HUB.step_delay_ms

    server = LiveDashboardServer(host="127.0.0.1", port=int(args.live_port))
    dash_url = await server.start()
    print(f"[OK] ON동네 Nebula + CAKE 실시간 관제 대시보드 가동: {dash_url}")

    run_exit_code = 0

    async def _on_web_trigger(params: dict[str, Any]) -> None:
        nonlocal run_exit_code
        suite_name = str(params.get("suite") or "models-all")
        target_mode = str(params.get("target") or "emulate")
        model_spec = str(params.get("modelSpec") or "001")
        use_auto_emu = target_mode == "adb" and not args.serial
        run_ns = argparse.Namespace(
            command=suite_name,
            goal=params.get("goal", ""),
            save_model=None,
            model_spec=model_spec,
            url=args.url,
            target=target_mode,
            auto_emulator=use_auto_emu,
            avd=args.avd,
            cleanup_adb=(target_mode == "adb"),
            profile=args.profile,
            serial=args.serial,
            headed=False,
            preview=args.preview,
            no_auto_server=args.no_auto_server,
            cpu_throttle=args.cpu_throttle,
            max_steps=args.max_steps,
            json=False,
            verbose=args.verbose,
            fail_on_critical=False,
        )
        try:
            run_exit_code = await _run_suites(run_ns)
        except Exception as exc:  # noqa: BLE001
            run_exit_code = 1
            LIVE_HUB.log("ERROR", f"실행 중 오류 발생: {exc}", level="fail")
            LIVE_HUB.emit("status", {"running": False})

    LIVE_HUB.set_runner_callback(_on_web_trigger)

    if not args.no_open:
        try:
            webbrowser.open(dash_url)
        except Exception:  # noqa: BLE001
            pass

    if args.autostart and args.autostart != "none":
        await asyncio.sleep(1.4)
        if args.autostart == "os-e2e":
            LIVE_HUB.trigger_run({"suite": "os-e2e", "target": "adb", "stepDelayMs": LIVE_HUB.step_delay_ms})
        elif args.autostart in MODEL_ALIASES:
            LIVE_HUB.trigger_run(
                {
                    "suite": "model",
                    "modelSpec": args.autostart,
                    "target": args.target,
                    "stepDelayMs": LIVE_HUB.step_delay_ms,
                }
            )
        else:
            LIVE_HUB.trigger_run(
                {"suite": args.autostart, "goal": args.goal, "target": args.target, "stepDelayMs": LIVE_HUB.step_delay_ms}
            )

    if args.exit_after_autostart:
        while LIVE_HUB._run_task is not None and not LIVE_HUB._run_task.done():
            await asyncio.sleep(0.5)
        await asyncio.sleep(1.0)
        await server.stop()
        return run_exit_code

    print("[*] 브라우저에서 실시간 화면 스트림, 터치 파동, 상태 머신 점등을 확인하고 상단 버튼으로 재실행할 수 있습니다. (종료: Ctrl+C)")
    try:
        while True:
            await asyncio.sleep(3600)
    except asyncio.CancelledError:
        pass
    finally:
        await server.stop()
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="ON동네 PWA 2-Tier 하이브리드(CDP + Stateless ADB / Headless Emulator) 진단 하네스")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--url", default=None, help="대상 웹/PWA 주소 (기본: dev 5173 / preview 4173)")
    common.add_argument(
        "--target",
        choices=("emulate", "adb"),
        default="emulate",
        help="실행 대상: Tier 1 PC CDP 모바일 에뮬레이션(emulate) 또는 Tier 2 안드로이드 ADB(adb)",
    )
    common.add_argument(
        "--auto-emulator",
        action="store_true",
        help="실기기 없이 포터블 헤드리스 Android Emulator를 자동 부팅해 `--target adb`로 검증 후 종료",
    )
    common.add_argument(
        "--avd",
        default=DEFAULT_AVD_NAME,
        help=f"부팅할 포터블 AVD 이름 (기본: {DEFAULT_AVD_NAME})",
    )
    common.add_argument(
        "--cleanup-adb",
        action="store_true",
        help="실행 종료 시 `adb kill-server`까지 호출해 백그라운드 adb.exe 프로세스를 0개로 정리",
    )
    common.add_argument(
        "--profile",
        choices=tuple(DEVICE_PROFILES.keys()),
        default="galaxy-s23",
        help="에뮬레이션 기기 프로필 (기본: galaxy-s23 360x800)",
    )
    common.add_argument("--serial", default=None, help="ADB 다중 기기 연결 시 대상 시리얼 번호")
    common.add_argument("--headed", action="store_true", help="브라우저 또는 에뮬레이터 창을 화면에 표시")
    common.add_argument("--preview", action="store_true", help="프로덕션 빌드(vite preview, SW 활성화) 대상으로 실행")
    common.add_argument("--no-auto-server", action="store_true", help="로컬 Vite 서버 자동 기동 비활성화")
    common.add_argument("--cpu-throttle", type=int, default=4, help="성능 계측 시 모바일 CPU 감속 배율 (기본: 4)")
    common.add_argument("--max-steps", type=int, default=20, help="MBT 상태 전이 탐색 최대 스텝 수 (기본: 20)")
    common.add_argument("--json", action="store_true", help="표준 출력으로 JSON 리포트 출력 (AI 에이전트 연동용)")
    common.add_argument("--verbose", action="store_true", help="INFO 등급 항목까지 콘솔에 모두 표시")
    common.add_argument("--fail-on-critical", action="store_true", help="CRITICAL 이슈 발견 시 종료 코드 1 반환")

    sub = p.add_subparsers(dest="command", required=True)
    doc = sub.add_parser("doctor", parents=[common], help="로컬 Playwright, Frontend, ADB, 포터블 에뮬레이터 상태 점검")
    doc.set_defaults(url="http://localhost:5173")

    sub.add_parser("emulator-up", parents=[common], help="[Tier 2] 포터블 헤드리스 Android Emulator 부팅")
    sub.add_parser("emulator-down", parents=[common], help="[Tier 2] 실행 중인 Android Emulator 및 백그라운드 adb 데몬 완전 종료")

    adb_s = sub.add_parser("adb-setup", parents=[common], help="[Nebula] 안드로이드 adb reverse(Secure Context) + CDP 포워딩")
    adb_s.set_defaults(url="http://localhost:5173")

    adb_u = sub.add_parser("adb-ui", parents=[common], help="[Nebula] 안드로이드 OS 네이티브 화면(uiautomator) 덤프 및 시스템 권한 팝업 터치")
    adb_u.add_argument("--allow-perm", action="store_true", help="OS 위치/알림 권한 허용 버튼 자동 탭")
    adb_u.add_argument("--deny-perm", action="store_true", help="OS 위치/알림 권한 거부 버튼 자동 탭")
    adb_u.add_argument("--tap-text", default=None, help="지정한 텍스트/설명을 가진 OS 네이티브 버튼 탭")

    ax_d = sub.add_parser("ax-dump", parents=[common], help="[CAKE] 현재 화면의 순수 CDP 접근성 트리(role, name, states, within, size) 추출")
    ax_d.add_argument("--route", default="/", help="덤프할 화면 경로 (기본: /)")
    ax_d.add_argument("--interactive-only", action="store_true", help="조작 가능한 컨트롤 노드만 출력")

    mod_p = sub.add_parser("model", parents=[common], help="[CAKE] CSS 셀렉터 0%% 선언형 JSON 상태 머신(MBT) 엣지 커버리지 실행")
    mod_p.add_argument("model_spec", nargs="?", default="001", help="모델 별칭(001~006) 또는 models/*.json 경로")

    sub.add_parser("models-all", parents=[common], help="[CAKE 전 명세] 001~006 선언형 상태 머신 전체 순차 실행 및 통합 리포트")

    nl = sub.add_parser("nl", parents=[common], help="자연어 목표를 실행하고 성공 경로를 MBT 모델로 저장")
    nl.add_argument("goal", help="예: 비로그인으로 112 시트 열어봐")
    nl.add_argument("--save-model", type=Path, help="새 모델 파일 경로 (기본 models/nl-일시.json)")

    live_p = sub.add_parser("live", parents=[common], help="[Nebula + CAKE] 실시간 단말 화면 스트리밍 + 터치 파동 + 상태 머신 점등 웹 관제 대시보드")
    live_p.add_argument("--goal", default="", help="--autostart nl 실행 목표")
    live_p.add_argument("--live-port", type=int, default=7700, help="관제 대시보드 웹 포트 (기본: 7700)")
    live_p.add_argument("--step-delay", type=int, default=550, help="눈으로 따라가기 좋은 전이 간 관전 딜레이 ms (기본: 550)")
    live_p.add_argument(
        "--autostart",
        default="models-all",
        help="대시보드 오픈 직후 자동 시작할 스위트 (models-all, 001~006, nl, os-e2e, none; 기본: models-all)",
    )
    live_p.add_argument("--no-open", action="store_true", help="브라우저 창 자동 오픈 생략")
    live_p.add_argument("--exit-after-autostart", action="store_true", help="자동 주행 1회 완료 후 서버 종료")

    sub.add_parser("os-e2e", parents=[common], help="[Tier 2 OS Gate] 안드로이드 OS 권한 팝업, 슬립/깨우기, Wi-Fi 단절 복구, 모바일 Chrome APK 360px 검증")
    sub.add_parser("smoke", parents=[common], help="[Tier 1] 미구현 경고 없이 현재 화면 에러, 빈화면, 360px 깨짐만 5초 스모크 체크")
    sub.add_parser("mr-001", parents=[common], help="[MR 리뷰] 001 선언형 접근성 상태 머신(models/001-citizen-alert.json) + 3D 캡처")
    sub.add_parser("ui", parents=[common], help="[Stage 1] 360px 레이아웃, 44px 터치, 겹침, CDP 접근성 트리 전수 스캔")
    sub.add_parser("perf", parents=[common], help="[Stage 1] 모바일 LCP/CLS/TBT, Three.js 유휴 루프/메모리 누수, PWA/SW 감사")
    sub.add_parser("track", parents=[common], help="[Stage 2] 002 수색 GPS, 오프라인 종료, 경보 해제 원기록 파기 시뮬레이션")
    sub.add_parser("explore", parents=[common], help="[Stage 3] Cake식 접근성 트리 기반 상태 전이(MBT) 탐색 퍼저")
    sub.add_parser("all", parents=[common], help="[전체 통합] Stage 1~3 전체 진단 실행 및 Markdown/JSON 리포트 생성")
    return p


def main() -> int:
    _configure_utf8_stdout()
    parser = build_parser()
    args = parser.parse_args()
    if args.command == "nl" or getattr(args, "autostart", None) == "nl":
        if args.command == "live" and (args.target != "emulate" or args.auto_emulator):
            parser.error("대시보드 자연어 주행은 --target emulate에서 지원합니다.")
        if not 1 <= len(args.goal.strip()) <= 500 or args.max_steps < 1:
            parser.error("1~500자 목표와 양수인 --max-steps가 필요합니다.")
        if getattr(args, "save_model", None) and args.save_model.exists():
            parser.error(f"이미 존재하는 모델 경로입니다. {args.save_model}")
    if args.command == "doctor":
        return cmd_doctor(args)
    if args.command == "emulator-up":
        return cmd_emulator_up(args)
    if args.command == "emulator-down":
        return cmd_emulator_down(args)
    if args.command == "adb-setup":
        return cmd_adb_setup(args)
    if args.command == "adb-ui":
        return cmd_adb_ui(args)
    if args.command == "ax-dump":
        return asyncio.run(_cmd_ax_dump(args))
    if args.command == "live":
        return asyncio.run(_cmd_live(args))
    return asyncio.run(_run_suites(args))


if __name__ == "__main__":
    raise SystemExit(main())
