from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass, field
import os
from pathlib import Path
import subprocess
import time
from typing import Any, AsyncIterator
import urllib.request

from playwright.async_api import Browser, BrowserContext, CDPSession, Page, async_playwright

from .adb_bridge import AdbBridge
from .platform_util import IS_WINDOWS, kill_tree, popen_group_kwargs, shell_cmd
from .config import (
    DEVICE_PROFILES,
    FRONTEND_DIR,
    Finding,
    detect_privacy_leaks,
    redact_sensitive,
)


def _find_fallback_chrome_executable() -> str | None:
    """Playwright 기본 바이너리 버전 불일치 시 로컬 ms-playwright 또는 Chrome 실행 파일을 찾는다."""
    if IS_WINDOWS:
        ms_pw = Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright"
        pattern = "chromium-*/chrome-win64/chrome.exe"
        installed = (
            Path("C:/Program Files/Google/Chrome/Application/chrome.exe"),
            Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe"),
        )
    else:
        ms_pw = Path.home() / "Library" / "Caches" / "ms-playwright"
        pattern = "chromium-*/chrome-mac*/*.app/Contents/MacOS/*"
        installed = (
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
        )
    if ms_pw.is_dir():
        chromes = sorted(
            (c for c in ms_pw.glob(pattern) if c.is_file()),
            key=lambda c: next(part for part in c.parts if part.startswith("chromium-")),
            reverse=True,
        )
        if chromes:
            return str(chromes[0])
    for candidate in installed:
        if candidate.is_file():
            return str(candidate)
    return None


def is_url_reachable(url: str, timeout: float = 1.5) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status < 500
    except Exception:  # noqa: BLE001
        return False


class ManagedFrontendServer:
    """대상 URL이 떠 있지 않을 때 로컬 ON동네 frontend(dev 또는 preview)를 자동으로 띄우고 정리한다."""

    def __init__(
        self,
        frontend_dir: Path = FRONTEND_DIR,
        *,
        mode: str = "dev",
        port: int = 5173,
    ) -> None:
        self.frontend_dir = frontend_dir
        self.mode = mode  # "dev" | "preview"
        self.port = port
        self._proc: subprocess.Popen | None = None

    @property
    def base_url(self) -> str:
        return f"http://localhost:{self.port}"

    def ensure_running(self, target_url: str | None = None) -> str:
        url = (target_url or self.base_url).rstrip("/")
        if is_url_reachable(url):
            return url

        if not (self.frontend_dir / "package.json").is_file():
            raise RuntimeError(f"대상 서버({url})가 꺼져 있고 frontend 경로({self.frontend_dir})를 찾을 수 없습니다.")

        if not (self.frontend_dir / "node_modules").is_dir():
            raise RuntimeError(
                f"`{self.frontend_dir / 'node_modules'}`가 없습니다. 먼저 frontend에서 `npm install`을 실행하세요."
            )

        if self.mode == "preview":
            dist_dir = self.frontend_dir / "dist"
            if not dist_dir.is_dir():
                build = subprocess.run(
                    shell_cmd(["npm", "run", "build"]),
                    cwd=str(self.frontend_dir),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    check=False,
                )
                if build.returncode != 0:
                    raise RuntimeError(f"`npm run build` 실패:\n{build.stdout}\n{build.stderr}")
            cmd = shell_cmd(["npx", "vite", "preview", "--host", "--port", str(self.port), "--strictPort"])
        else:
            cmd = shell_cmd(["npx", "vite", "--host", "--port", str(self.port), "--strictPort"])

        self._proc = subprocess.Popen(
            cmd,
            cwd=str(self.frontend_dir),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **popen_group_kwargs(),
        )

        deadline = time.time() + 20.0
        while time.time() < deadline:
            if self._proc.poll() is not None:
                raise RuntimeError(f"Vite {self.mode} 서버가 비정상 종료되었습니다 (code={self._proc.returncode}).")
            if is_url_reachable(self.base_url):
                return self.base_url
            time.sleep(0.3)

        self.stop()
        raise RuntimeError(f"Vite {self.mode} 서버({self.base_url}) 시작 시간 초과 (20s).")

    def stop(self) -> None:
        if self._proc:
            kill_tree(self._proc)
        self._proc = None


@dataclass
class TelemetryCollector:
    """실행 중 발생하는 콘솔 에러·미처리 예외·네트워크 실패·헌법 III 비식별 위반을 실시간 수집한다."""

    console_errors: list[dict[str, str]] = field(default_factory=list)
    page_errors: list[dict[str, str]] = field(default_factory=list)
    network_failures: list[dict[str, Any]] = field(default_factory=list)
    privacy_leaks: list[dict[str, Any]] = field(default_factory=list)
    tracked_requests: list[dict[str, Any]] = field(default_factory=list)

    def attach(self, page: Page) -> None:
        def on_console(msg: Any) -> None:
            text = msg.text or ""
            leaks = detect_privacy_leaks(text)
            if leaks:
                self.privacy_leaks.append(
                    {
                        "source": f"console.{msg.type}",
                        "route": page.url,
                        "kinds": leaks,
                        "preview": redact_sensitive(text[:240]),
                        # Vue 경고의 컴포넌트 추적(props 값 포함)은 개발 빌드에서만 찍힌다. 배포 노출과 구분한다.
                        "dev_only": text.lstrip().startswith("[Vue warn]"),
                    }
                )
            if msg.type == "error":
                # 카카오 지도 SDK 키 미설정 시 의도된 fallback(KakaoMap.vue MapPlaceholder)은 구분
                self.console_errors.append(
                    {
                        "route": page.url,
                        "text": redact_sensitive(text[:300]),
                    }
                )

        def on_pageerror(err: Exception) -> None:
            text = str(err)
            self.page_errors.append(
                {
                    "route": page.url,
                    "text": redact_sensitive(text[:400]),
                }
            )

        def on_request(req: Any) -> None:
            if "/api/" in req.url or "/searches" in req.url or "/tracks" in req.url:
                self.tracked_requests.append(
                    {
                        "ts": time.time(),
                        "method": req.method,
                        "url": redact_sensitive(req.url),
                    }
                )

        def on_request_failed(req: Any) -> None:
            # 외부 카카오 SDK 스크립트가 키 미설정으로 막히는 경우는 별도 기록
            failure = req.failure
            self.network_failures.append(
                {
                    "route": page.url,
                    "method": req.method,
                    "url": redact_sensitive(req.url),
                    "reason": str(failure),
                }
            )

        def on_response(resp: Any) -> None:
            if "/api/" in resp.url and resp.status >= 500:
                self.network_failures.append(
                    {
                        "route": page.url,
                        "method": resp.request.method,
                        "url": redact_sensitive(resp.url),
                        "reason": f"HTTP {resp.status}",
                    }
                )

        page.on("console", on_console)
        page.on("pageerror", on_pageerror)
        page.on("request", on_request)
        page.on("requestfailed", on_request_failed)
        page.on("response", on_response)

    def to_findings(self) -> list[Finding]:
        findings: list[Finding] = []
        for idx, err in enumerate(self.page_errors, 1):
            findings.append(
                Finding(
                    id=f"RUNTIME-ERR-{idx:02d}",
                    category="UI",
                    severity="CRITICAL",
                    route=err["route"],
                    title="미처리 런타임 예외(Uncaught PageError) 발생",
                    detail=err["text"],
                    spec_ref="CLAUDE.md 완료 기준 / 프론트 런타임 안정성",
                    suggestion="비동기 API 실패 또는 null 참조에 try/catch 및 옵셔널 가드를 추가하세요.",
                )
            )
        for idx, leak in enumerate(self.privacy_leaks, 1):
            dev_only = bool(leak.get("dev_only"))
            findings.append(
                Finding(
                    id=f"PRIVACY-LEAK-{idx:02d}",
                    category="PRIVACY",
                    severity="LOW" if dev_only else "HIGH",
                    route=leak["route"],
                    title=(
                        f"[개발 빌드 Vue 경고 안] 콘솔에 민감 정보({', '.join(leak['kinds'])}) 출력"
                        if dev_only
                        else f"콘솔 로그에 민감 정보({', '.join(leak['kinds'])}) 출력 감지"
                    ),
                    detail=f"{leak['source']}: {leak['preview']}",
                    spec_ref="헌법 III & FR-025 (로그·테스트 증거 비식별 의무)",
                    suggestion="브라우저 콘솔에 원좌표·JWT·인증키를 출력하는 디버그 로그를 제거하세요.",
                )
            )
        return findings


@dataclass
class ActiveSession:
    target: str  # "emulate" | "adb"
    base_url: str
    profile_name: str
    browser: Browser
    context: BrowserContext
    page: Page
    cdp: CDPSession
    telemetry: TelemetryCollector
    adb: AdbBridge | None = None
    device_meta: dict[str, Any] = field(default_factory=dict)


# 브라우저 초기화 시 심는 경량 계측 훅 (Geolocation watch 카운터, WakeLock 스파이, LCP/CLS/LongTask 수집)
INSTRUMENTATION_INIT_SCRIPT = r"""
(() => {
  if (window.__ondProbe) return;
  const state = {
    activeWatches: new Set(),
    totalWatchCalls: 0,
    totalGetPosCalls: 0,
    syntheticWatchCallbacks: new Map(),
    wakeLockRequests: 0,
    wakeLockActive: false,
    lcpMs: 0,
    lcpElement: '',
    cls: 0,
    clsShifts: [],
    inpMs: 0,
    lastEventMs: 0,
    lastEventName: '',
    longTasks: [],
    rafCount: 0,
    rafCounting: false,
  };

  const describeDomNode = (el) => {
    if (!el || !el.tagName) return 'unknown';
    const tag = el.tagName.toLowerCase();
    const id = el.id ? '#' + el.id : '';
    const cls = (el.className && typeof el.className === 'string')
      ? '.' + el.className.trim().split(/\s+/).slice(0, 2).join('.')
      : '';
    return tag + id + cls;
  };

  // Performance Observers (LCP, CLS with exact shifted rects, Event/INP, LongTask)
  try {
    new PerformanceObserver((list) => {
      for (const e of list.getEntries()) {
        state.lcpMs = Math.max(state.lcpMs, e.startTime);
        state.lcpElement = describeDomNode(e.element);
      }
    }).observe({ type: 'largest-contentful-paint', buffered: true });
  } catch {}

  try {
    new PerformanceObserver((list) => {
      for (const e of list.getEntries()) {
        if (!e.hadRecentInput) {
          state.cls += e.value;
          const srcs = (e.sources || []).slice(0, 3).map((s) => ({
            selector: describeDomNode(s.node),
            prev: s.previousRect ? {
              x: Math.round(s.previousRect.x),
              y: Math.round(s.previousRect.y),
              w: Math.round(s.previousRect.width),
              h: Math.round(s.previousRect.height),
            } : null,
            curr: s.currentRect ? {
              x: Math.round(s.currentRect.x),
              y: Math.round(s.currentRect.y),
              w: Math.round(s.currentRect.width),
              h: Math.round(s.currentRect.height),
            } : null,
          }));
          if (e.value >= 0.0005) {
            state.clsShifts.push({
              ts: Math.round(e.startTime),
              value: Number(e.value.toFixed(4)),
              sources: srcs,
            });
            if (state.clsShifts.length > 30) state.clsShifts.shift();
          }
        }
      }
    }).observe({ type: 'layout-shift', buffered: true });
  } catch {}

  try {
    new PerformanceObserver((list) => {
      for (const e of list.getEntries()) {
        const dur = Math.round(e.duration || 0);
        if (dur > 0) {
          state.lastEventMs = dur;
          state.lastEventName = e.name || 'interaction';
          state.inpMs = Math.max(state.inpMs, dur);
        }
      }
    }).observe({ type: 'event', durationThreshold: 16, buffered: true });
  } catch {}

  try {
    new PerformanceObserver((list) => {
      for (const e of list.getEntries()) {
        state.longTasks.push({ start: Math.round(e.startTime), duration: Math.round(e.duration) });
      }
    }).observe({ type: 'longtask', buffered: true });
  } catch {}

  // requestAnimationFrame 카운터 (Three.js 무한 렌더 루프 감시용)
  const origRaf = window.requestAnimationFrame.bind(window);
  window.requestAnimationFrame = function(cb) {
    if (state.rafCounting) state.rafCount += 1;
    return origRaf(cb);
  };

  // Geolocation 스파이 + 정밀 시나리오(accuracy/timestamp) 주입 브리지
  if (navigator.geolocation) {
    const origWatch = navigator.geolocation.watchPosition.bind(navigator.geolocation);
    const origClear = navigator.geolocation.clearWatch.bind(navigator.geolocation);
    const origGet = navigator.geolocation.getCurrentPosition.bind(navigator.geolocation);

    navigator.geolocation.getCurrentPosition = function(success, error, options) {
      state.totalGetPosCalls += 1;
      if (state.forceDenyGeo) {
        if (error) setTimeout(() => error({ code: 1, message: 'User denied Geolocation', PERMISSION_DENIED: 1 }), 10);
        return;
      }
      return origGet(success, error, options);
    };

    navigator.geolocation.watchPosition = function(success, error, options) {
      state.totalWatchCalls += 1;
      if (state.forceDenyGeo) {
        if (error) setTimeout(() => error({ code: 1, message: 'User denied Geolocation', PERMISSION_DENIED: 1 }), 10);
        return -1;
      }
      const id = origWatch(success, error, options);
      state.activeWatches.add(id);
      state.syntheticWatchCallbacks.set(id, { success, error });
      return id;
    };

    navigator.geolocation.clearWatch = function(id) {
      state.activeWatches.delete(id);
      state.syntheticWatchCallbacks.delete(id);
      return origClear(id);
    };
  }

  // Screen Wake Lock 스파이 (지원되지 않는 환경에서도 표준 폴리필 + 상태 추적 제공)
  const wrapWakeLock = () => {
    const origWakeLock = navigator.wakeLock;
    const requestFn = async (type = 'screen') => {
      state.wakeLockRequests += 1;
      state.wakeLockActive = true;
      let realSentinel = null;
      if (origWakeLock && origWakeLock.request) {
        try { realSentinel = await origWakeLock.request(type); } catch {}
      }
      const listeners = [];
      const sentinel = {
        released: false,
        type,
        addEventListener: (ev, fn) => listeners.push([ev, fn]),
        removeEventListener: () => {},
        release: async () => {
          sentinel.released = true;
          state.wakeLockActive = false;
          if (realSentinel && realSentinel.release) {
            try { await realSentinel.release(); } catch {}
          }
          for (const [ev, fn] of listeners) {
            if (ev === 'release') try { fn(new Event('release')); } catch {}
          }
        },
      };
      return sentinel;
    };
    try {
      Object.defineProperty(navigator, 'wakeLock', {
        configurable: true,
        value: { request: requestFn },
      });
    } catch {}
  };
  wrapWakeLock();

  window.__ondProbe = {
    getSnapshot() {
      return {
        activeWatchCount: state.activeWatches.size,
        totalWatchCalls: state.totalWatchCalls,
        totalGetPosCalls: state.totalGetPosCalls,
        wakeLockRequests: state.wakeLockRequests,
        wakeLockActive: state.wakeLockActive,
        lcpMs: Math.round(state.lcpMs),
        lcpElement: state.lcpElement,
        cls: Number(state.cls.toFixed(4)),
        clsShifts: state.clsShifts.slice(-8),
        inpMs: Math.round(state.inpMs),
        lastEventMs: Math.round(state.lastEventMs),
        lastEventName: state.lastEventName,
        longTaskCount: state.longTasks.length,
        totalBlockingTimeMs: state.longTasks.reduce((acc, t) => acc + Math.max(0, t.duration - 50), 0),
        maxLongTaskMs: state.longTasks.reduce((acc, t) => Math.max(acc, t.duration), 0),
        rafCount: state.rafCount,
      };
    },
    drainRecentShifts() {
      const out = state.clsShifts.slice();
      state.clsShifts = [];
      return out;
    },
    resetPerf() {
      state.lcpMs = 0;
      state.cls = 0;
      state.clsShifts = [];
      state.inpMs = 0;
      state.lastEventMs = 0;
      state.longTasks = [];
    },
    startRafCount() {
      state.rafCount = 0;
      state.rafCounting = true;
    },
    stopRafCount() {
      state.rafCounting = false;
      return state.rafCount;
    },
    setForceDenyGeo(flag) {
      state.forceDenyGeo = !!flag;
    },
    pushSyntheticPosition({ lat, lng, accuracy = 12, speed = null, timestamp = Date.now() }) {
      const pos = {
        coords: {
          latitude: lat,
          longitude: lng,
          accuracy,
          altitude: null,
          altitudeAccuracy: null,
          heading: null,
          speed,
        },
        timestamp,
      };
      let delivered = 0;
      for (const { success } of state.syntheticWatchCallbacks.values()) {
        if (typeof success === 'function') {
          success(pos);
          delivered += 1;
        }
      }
      return delivered;
    },
  };
})();
"""


# vite dev에만 붙는 개발 도구 레이어. 앱 화면이 아니므로 측정에서 치운다.
# 하단 가운데 떠 있어 하단 탭·고정 버튼을 덮고 클릭을 먹는다 (2026-12-21 002 '수색 참여하기' 미동작 오진 원인).
DEV_OVERLAY_HIDE_SCRIPT = r"""
(() => {
  // vite-error-overlay는 진짜 빌드 오류라 숨기지 않는다
  const css = '#__vue-devtools-container__ { display: none !important; }';
  const put = () => {
    if (document.getElementById('__ond-probe-hide-dev-overlay__')) return;
    const st = document.createElement('style');
    st.id = '__ond-probe-hide-dev-overlay__';
    st.textContent = css;
    (document.head || document.documentElement).appendChild(st);
  };
  if (document.documentElement) put();
  document.addEventListener('DOMContentLoaded', put, { once: true });
})();
"""


async def _launch_local_browser(pw: Any, headless: bool = True) -> Browser:
    launch_args = [
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
    ]
    try:
        return await pw.chromium.launch(headless=headless, chromium_sandbox=False, args=launch_args)
    except Exception:  # noqa: BLE001
        exe = _find_fallback_chrome_executable()
        if not exe:
            raise
        return await pw.chromium.launch(
            executable_path=exe,
            headless=headless,
            chromium_sandbox=False,
            args=launch_args,
        )


@asynccontextmanager
async def open_probe_session(
    *,
    base_url: str,
    target: str = "emulate",  # "emulate" | "adb"
    profile_name: str = "galaxy-s23",
    headless: bool = True,
    adb_serial: str | None = None,
    grant_geolocation: bool = True,
    initial_coords: dict[str, float] | None = None,
) -> AsyncIterator[ActiveSession]:
    """
    PC CDP 모바일 에뮬레이션(`target='emulate'`)과 안드로이드 실기기(`target='adb'`)를
    동일한 `ActiveSession(page, cdp, telemetry)` 인터페이스로 묶어 연다.
    """
    coords = initial_coords or {"latitude": 37.5006, "longitude": 127.0364, "accuracy": 12.0}
    telemetry = TelemetryCollector()

    async with async_playwright() as pw:
        if target == "adb":
            adb = AdbBridge(serial=adb_serial)
            # 초기 기동 시 about:blank로 열어 계측 스크립트(window.__ondProbe) 부착 전에 홈(/)의 자동 위치 요청이 먼저 소비되지 않게 한다
            tunnel = adb.setup_pwa_tunnel(open_url="about:blank")
            browser = await pw.chromium.connect_over_cdp(str(tunnel["cdp_endpoint"]))
            context = browser.contexts[0] if browser.contexts else await browser.new_context()
            created_new_page = not bool(context.pages)
            page = context.pages[0] if context.pages else await context.new_page()
            try:
                await page.bring_to_front()
            except Exception:  # noqa: BLE001
                pass
            await page.add_init_script(INSTRUMENTATION_INIT_SCRIPT)
            await page.add_init_script(DEV_OVERLAY_HIDE_SCRIPT)
            telemetry.attach(page)
            cdp = await context.new_cdp_session(page)
            for domain in ("Page.enable", "Accessibility.enable", "Performance.enable", "Network.enable", "Runtime.enable"):
                try:
                    await cdp.send(domain)
                except Exception:  # noqa: BLE001
                    pass
            try:
                await cdp.send("Page.addScriptToEvaluateOnNewDocument", {"source": INSTRUMENTATION_INIT_SCRIPT})
                await cdp.send("Page.addScriptToEvaluateOnNewDocument", {"source": DEV_OVERLAY_HIDE_SCRIPT})
            except Exception:  # noqa: BLE001
                pass
            if grant_geolocation:
                try:
                    await cdp.send("Emulation.setGeolocationOverride", coords)
                except Exception:  # noqa: BLE001
                    pass

            dev = tunnel["device"]
            meta = {
                "mode": "adb",
                "serial": dev.serial,
                "model": dev.model,
                "devtools_socket": tunnel["devtools_socket"],
                "reversed_ports": tunnel["reversed_ports"],
            }
            try:
                yield ActiveSession(
                    target="adb",
                    base_url=base_url.rstrip("/"),
                    profile_name="android-real-device",
                    browser=browser,
                    context=context,
                    page=page,
                    cdp=cdp,
                    telemetry=telemetry,
                    adb=adb,
                    device_meta=meta,
                )
            finally:
                if created_new_page:
                    try:
                        await page.close()
                    except Exception:  # noqa: BLE001
                        pass
        else:
            profile = DEVICE_PROFILES.get(profile_name, DEVICE_PROFILES["galaxy-s23"])
            browser = await _launch_local_browser(pw, headless=headless)
            permissions = ["geolocation"] if grant_geolocation else []
            context = await browser.new_context(
                viewport=profile["viewport"],
                device_scale_factor=profile["device_scale_factor"],
                is_mobile=profile["is_mobile"],
                has_touch=profile["has_touch"],
                user_agent=profile["user_agent"],
                locale="ko-KR",
                timezone_id="Asia/Seoul",
                permissions=permissions,
                geolocation=coords if grant_geolocation else None,
            )
            await context.add_init_script(INSTRUMENTATION_INIT_SCRIPT)
            await context.add_init_script(DEV_OVERLAY_HIDE_SCRIPT)
            page = await context.new_page()
            telemetry.attach(page)
            cdp = await context.new_cdp_session(page)
            for domain in ("Accessibility.enable", "Performance.enable", "Network.enable", "Runtime.enable"):
                try:
                    await cdp.send(domain)
                except Exception:  # noqa: BLE001
                    pass
            try:
                yield ActiveSession(
                    target="emulate",
                    base_url=base_url.rstrip("/"),
                    profile_name=profile_name,
                    browser=browser,
                    context=context,
                    page=page,
                    cdp=cdp,
                    telemetry=telemetry,
                    adb=None,
                    device_meta={"mode": "emulate", "profile": profile["label"]},
                )
            finally:
                await context.close()
                await browser.close()
