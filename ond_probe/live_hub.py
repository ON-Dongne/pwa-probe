"""
토스 네뷸라(Nebula) + 케이크(CAKE) 스타일 실시간 디바이스 팜 관제 허브 (`live_hub.py`).

외부 웹 프레임워크 의존성 없이 순수 Python `asyncio` HTTP + SSE(`text/event-stream`)와 `Pillow`만으로:
  1) 실시간 기기 화면 스트리밍:
     - Tier 1 (`emulate`): CDP `Page.startScreencast` + 주기 스냅샷 보강 (360x800 JPEG)
     - Tier 2 (`adb`)    : `adb exec-out screencap -p` 안드로이드 하드웨어 프레임버퍼 캡처(상단 상태바, 주소창,
                           OS 네이티브 권한 팝업, Wi-Fi 단절 아이콘, 슬립 암전 포함) -> 360x800 JPEG 실시간 송출
  2) 터치/접근성 하이라이트 오버레이:
     - `PureAXEngine.click()` 및 `AndroidUIAutomator.tap()` 호출 순간 정규화 좌표 `(nx, ny)`와 박스 영역을 브로드캐스트해
       관제 화면의 폰 베젤 위에 터치 파동(Ripple)과 매칭된 접근성 노드 박스를 즉시 표시
  3) 실시간 상태 머신(MBT) 점등 및 인터랙티브 실행 제어:
     - 현재 진입한 상태(State), 건너가는 전이 화살표(Edge), `PASS`/`FAIL` 판정, OS 제어 이벤트를 실시간 송출하고,
       웹 대시보드에서 스위트 실행(`001`~`006`, `models-all`, `os-e2e`)과 관전 속도(`step_delay_ms`)를 직접 제어
"""
from __future__ import annotations

import asyncio
import base64
from io import BytesIO
import json
from pathlib import Path
import re
import time
from typing import Any, Callable, Coroutine

from PIL import Image

from .adb_bridge import AdbBridge
from .config import _redact_obj
from .replay_recorder import REPLAYS_DIR, list_recent_replays
from .self_healer import HEALING_DIR, list_recent_healing_reports
from .session import ActiveSession


class LiveTelemetryHub:
    """실행 중인 세션/러너와 웹 관제 대시보드(SSE 클라이언트들) 사이의 싱글턴 이벤트 허브."""

    def __init__(self) -> None:
        self.enabled: bool = False
        self.step_delay_ms: int = 550
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self.last_frame: dict[str, Any] | None = None
        self.last_model: dict[str, Any] | None = None
        self.last_vitals: dict[str, Any] | None = None
        self.vitals_history: list[dict[str, Any]] = []
        self.last_status: dict[str, Any] = {
            "running": False,
            "suite": "idle",
            "target": "emulate",
            "device": "대기 중",
            "stepDelayMs": 550,
            "passed": 0,
            "failed": 0,
            "total": 0,
        }
        self.recent_logs: list[dict[str, Any]] = []
        self._streamer_task: asyncio.Task[Any] | None = None
        self._streamer_stop: bool = False
        self._run_task: asyncio.Task[Any] | None = None
        self._runner_callback: Callable[[dict[str, Any]], Coroutine[Any, Any, None]] | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self.enabled = True

    def set_runner_callback(
        self, cb: Callable[[dict[str, Any]], Coroutine[Any, Any, None]]
    ) -> None:
        self._runner_callback = cb

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        self._subscribers.add(q)
        # 신규 접속 브라우저에 최신 상태/모델/Vitals/최근 로그/마지막 화면 프레임을 즉시 하이드레이션한다
        self._push_to_queue(q, {"type": "status", **self.last_status})
        if self.last_model:
            self._push_to_queue(q, self.last_model)
        if self.last_vitals:
            self._push_to_queue(q, self.last_vitals)
        if self.vitals_history:
            self._push_to_queue(q, {"type": "vitals_history", "items": self.vitals_history[-40:]})
        for item in self.recent_logs[-40:]:
            self._push_to_queue(q, item)
        if self.last_frame:
            self._push_to_queue(q, self.last_frame)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(q)

    @staticmethod
    def _push_to_queue(q: asyncio.Queue[dict[str, Any]], payload: dict[str, Any]) -> None:
        if q.full():
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            q.put_nowait(payload)
        except asyncio.QueueFull:
            pass

    def emit(self, event_type: str, data: dict[str, Any]) -> None:
        if not self.enabled:
            return
        payload = {
            "type": event_type,
            "ts": round(time.time(), 3),
            **data,
        }
        if event_type != "frame":
            # 헌법 III 비식별 마스킹 적용 (이미지 base64 프레임 제외)
            payload = _redact_obj(payload)

        if event_type == "frame":
            self.last_frame = payload
        elif event_type == "model_init":
            self.last_model = payload
        elif event_type == "vitals":
            self.last_vitals = payload
            self.vitals_history.append(
                {
                    "label": payload.get("label", ""),
                    "route": payload.get("route", ""),
                    "cls": payload.get("cls", 0.0),
                    "inpMs": payload.get("inpMs", 0),
                    "tbtMs": payload.get("tbtMs", 0),
                    "lcpMs": payload.get("lcpMs", 0),
                    "jsHeapMb": payload.get("jsHeapMb", 0.0),
                    "domNodes": payload.get("domNodes", 0),
                    "geometries": (payload.get("gpu") or {}).get("geometries", 0),
                    "triangles": (payload.get("gpu") or {}).get("triangles", 0),
                }
            )
            if len(self.vitals_history) > 60:
                self.vitals_history = self.vitals_history[-60:]
        elif event_type == "status":
            self.last_status.update(payload)
        elif event_type == "log":
            self.recent_logs.append(payload)
            if len(self.recent_logs) > 120:
                self.recent_logs = self.recent_logs[-120:]

        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._broadcast_now, payload)

    def _broadcast_now(self, payload: dict[str, Any]) -> None:
        for q in list(self._subscribers):
            self._push_to_queue(q, payload)

    def log(self, tag: str, message: str, *, level: str = "info", detail: str = "") -> None:
        self.emit(
            "log",
            {
                "tag": tag,
                "level": level,
                "message": message,
                "detail": detail,
                "clock": time.strftime("%H:%M:%S"),
            },
        )

    async def pace(self, factor: float = 1.0) -> None:
        """관전 모드 딜레이(슬라이더 조절 가능)만큼 자연스럽게 대기해 사람이 전이를 눈으로 따라갈 수 있게 한다."""
        if not self.enabled or self.step_delay_ms <= 0:
            return
        await asyncio.sleep((self.step_delay_ms * factor) / 1000.0)

    # ------------------------------------------------------------------
    # 실시간 화면 프레임 스트리머 (CDP Screencast & ADB Hardware Screencap)
    # ------------------------------------------------------------------
    async def start_session_stream(self, session: ActiveSession) -> None:
        await self.stop_session_stream()
        self._streamer_stop = False
        if session.target == "adb" and session.adb is not None:
            self._streamer_task = asyncio.create_task(self._stream_adb_framebuffer(session.adb))
        else:
            self._streamer_task = asyncio.create_task(self._stream_cdp_screencast(session))

    async def stop_session_stream(self) -> None:
        self._streamer_stop = True
        if self._streamer_task is not None:
            self._streamer_task.cancel()
            try:
                await self._streamer_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._streamer_task = None

    async def _stream_cdp_screencast(self, session: ActiveSession) -> None:
        cdp = session.cdp
        # The first navigation can destroy the JS context before streaming starts.
        vp = session.page.viewport_size or {}
        vw = int(vp.get("width") or 360)
        vh = int(vp.get("height") or 800)

        def on_frame(params: dict[str, Any]) -> None:
            b64 = params.get("data")
            sid = params.get("sessionId")
            if sid is not None:
                asyncio.create_task(self._ack_screencast(cdp, sid))
            if b64:
                self.emit(
                    "frame",
                    {
                        "source": "cdp",
                        "mime": "image/jpeg",
                        "width": vw,
                        "height": vh,
                        "data": b64,
                    },
                )

        try:
            cdp.on("Page.screencastFrame", on_frame)
            await cdp.send("Page.enable")
            await cdp.send(
                "Page.startScreencast",
                {
                    "format": "jpeg",
                    "quality": 76,
                    "maxWidth": 420,
                    "maxHeight": 900,
                    "everyNthFrame": 1,
                },
            )
        except Exception:  # noqa: BLE001
            pass

        try:
            while not self._streamer_stop:
                # 정지 화면에서도 최신 프레임이 유지되도록 450ms 주기로 경량 캡처 보강
                try:
                    shot = await cdp.send(
                        "Page.captureScreenshot",
                        {"format": "jpeg", "quality": 74},
                    )
                    b64 = shot.get("data")
                    if b64:
                        cur_vp = await session.page.evaluate(
                            "() => ({ w: window.innerWidth || 360, h: window.innerHeight || 800 })"
                        )
                        self.emit(
                            "frame",
                            {
                                "source": "cdp",
                                "mime": "image/jpeg",
                                "width": int(cur_vp.get("w") or vw),
                                "height": int(cur_vp.get("h") or vh),
                                "data": b64,
                            },
                        )
                except Exception:  # noqa: BLE001
                    pass
                await asyncio.sleep(0.42)
        finally:
            try:
                cdp.remove_listener("Page.screencastFrame", on_frame)
            except Exception:  # noqa: BLE001
                pass
            try:
                await cdp.send("Page.stopScreencast")
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    async def _ack_screencast(cdp: Any, session_id: Any) -> None:
        try:
            await cdp.send("Page.screencastFrameAck", {"sessionId": session_id})
        except Exception:  # noqa: BLE001
            pass

    async def _stream_adb_framebuffer(self, adb: AdbBridge) -> None:
        """
        안드로이드 OS 전체 하드웨어 프레임버퍼(`1080x2400`)를 캡처해
        상태바(Wi-Fi/시간), Chrome 주소창, OS 네이티브 권한 다이얼로그까지 실시간 JPEG로 송출한다.
        """
        while not self._streamer_stop:
            t0 = time.time()
            frame_payload = await asyncio.to_thread(self._capture_adb_jpeg, adb)
            if frame_payload:
                self.emit("frame", frame_payload)
            elapsed = time.time() - t0
            await asyncio.sleep(max(0.08, 0.25 - elapsed))

    @staticmethod
    def _capture_adb_jpeg(adb: AdbBridge) -> dict[str, Any] | None:
        try:
            dev = adb.pick_ready_device()
            res = adb._run(["exec-out", "screencap", "-p"], serial=dev.serial, binary=True, timeout=4.0)
            if res.returncode != 0 or not res.stdout:
                return None
            with Image.open(BytesIO(res.stdout)) as im:
                orig_w, orig_h = im.size
                target_w = 396
                target_h = max(1, int(round(orig_h * (target_w / max(1, orig_w)))))
                resized = im.resize((target_w, target_h), Image.Resampling.BILINEAR).convert("RGB")
                out = BytesIO()
                resized.save(out, format="JPEG", quality=75, optimize=False)
                b64 = base64.b64encode(out.getvalue()).decode("ascii")
                return {
                    "source": "adb-os",
                    "mime": "image/jpeg",
                    "width": orig_w,
                    "height": orig_h,
                    "data": b64,
                }
        except Exception:  # noqa: BLE001
            return None

    # ------------------------------------------------------------------
    # 웹 대시보드에서 요청한 스위트 비동기 실행 관리
    # ------------------------------------------------------------------
    def trigger_run(self, params: dict[str, Any]) -> tuple[bool, str]:
        if self._run_task is not None and not self._run_task.done():
            return False, "이미 검증 주행이 진행 중입니다."
        if self._runner_callback is None:
            return False, "실행 콜백이 등록되지 않았습니다."
        if params.get("suite") == "nl":
            from .nl_agent import GLOBAL_INTERVENTION_QUEUE

            goal = params.get("goal")
            if not isinstance(goal, str) or not 1 <= len(goal.strip()) <= 500:
                raise ValueError("목표는 1~500자로 입력하세요.")
            if params.get("target", "emulate") != "emulate":
                raise ValueError("화면 개입은 에뮬레이션에서만 지원합니다.")
            GLOBAL_INTERVENTION_QUEUE.clear()
            self.last_frame = None
            self.last_model = None
        if "stepDelayMs" in params:
            self.step_delay_ms = max(0, min(2500, int(params["stepDelayMs"])))
            self.last_status["stepDelayMs"] = self.step_delay_ms
        self._run_task = asyncio.create_task(self._runner_callback(params))
        return True, "주행을 시작했습니다."

    def intervene(self, data: dict[str, Any]) -> tuple[bool, str]:
        from .nl_agent import GLOBAL_INTERVENTION_QUEUE as queue

        if (not self._run_task or self._run_task.done() or not self.last_status["running"]
                or self.last_status["suite"] != "nl" or queue.should_finish()):
            return False, "진행 중인 자연어 주행이 없습니다."
        if data.get("kind") == "finish":
            queue.request_finish()
            return True, "종료를 요청했습니다."
        if data.get("kind") != "tap":
            raise ValueError("알 수 없는 조작입니다.")
        nx, ny = data.get("nx"), data.get("ny")
        if not all(type(v) in (int, float) and 0 <= v <= 1 for v in (nx, ny)):
            raise ValueError("화면 좌표가 올바르지 않습니다.")
        if not self.last_frame or self.last_frame["source"] != "cdp" or queue.pending_count():
            return False, "다음 화면이 표시된 후 다시 시도하세요."
        queue.enqueue_tap(nx, ny)
        return True, "선택한 위치의 접근성 요소를 확인합니다."


LIVE_HUB = LiveTelemetryHub()


def _artifact_file(path: str) -> tuple[Path, str] | None:
    """Serve only generated viewer assets, never arbitrary paths from report metadata."""
    if re.fullmatch(r"/replays/[A-Za-z0-9_-]+/(?:index\.html|replay\.gif|frames/frame-[0-9]+\.png)", path):
        root = REPLAYS_DIR
    elif re.fullmatch(r"/healing/[A-Za-z0-9._-]+-healing\.md", path):
        root = HEALING_DIR
    else:
        return None
    file = root / path.split("/", 2)[2]
    # 바로가기로 밖을 가리키는 파일은 막되, 폴더 위쪽의 바로가기(맥 /var -> /private/var)는 허용한다
    if not file.is_file() or file.resolve() != root.resolve() / path.split("/", 2)[2]:
        return None
    types = {".html": "text/html; charset=utf-8", ".gif": "image/gif",
             ".png": "image/png", ".md": "text/plain; charset=utf-8"}
    return file, types[file.suffix]


def _artifact_index(path: str) -> list[dict[str, Any]]:
    items = []
    if path == "/api/replays":
        for meta in list_recent_replays():
            url = f"/replays/{meta.get('replayId')}/index.html"
            if _artifact_file(url):
                items.append({"url": url, "model": meta.get("modelId"), "time": meta.get("createdAt"),
                              "detail": meta.get("edgeOrStep")})
    else:
        for meta in list_recent_healing_reports():
            url = f"/healing/{Path(meta['path']).with_suffix('.md').name}"
            if _artifact_file(url):
                items.append({"url": url, "model": meta["model_id"], "time": meta["generated_at"],
                              "detail": f"수정 제안 {meta['proposal_count']}건"})
    return items


class LiveDashboardServer:
    """순수 asyncio 기반 네뷸라 + 케이크 실시간 웹 대시보드 서버 (기본 http://127.0.0.1:7700)."""

    def __init__(self, *, host: str = "127.0.0.1", port: int = 7700) -> None:
        self.host = host
        self.port = port
        self._server: asyncio.AbstractServer | None = None
        self._html_path = Path(__file__).resolve().parent / "live_ui.html"

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    async def start(self) -> str:
        LIVE_HUB.bind_loop(asyncio.get_running_loop())
        self._server = await asyncio.start_server(self._handle_client, self.host, self.port)
        self.port = self._server.sockets[0].getsockname()[1]
        return self.url

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            req_line = await asyncio.wait_for(reader.readline(), timeout=5.0)
            if not req_line:
                writer.close()
                return
            parts = req_line.decode("utf-8", errors="replace").strip().split()
            if len(parts) < 2:
                writer.close()
                return
            method, raw_path = parts[0].upper(), parts[1]
            path = raw_path.split("?", 1)[0]

            headers = {}
            while True:
                hline = await asyncio.wait_for(reader.readline(), timeout=5.0)
                if not hline or hline in (b"\r\n", b"\n"):
                    break
                hstr = hline.decode("utf-8", errors="replace")
                name, _, value = hstr.partition(":")
                headers[name.lower()] = value.strip()

            host = headers.get("host", "").lower()
            origin = headers.get("origin")
            if (host not in {f"127.0.0.1:{self.port}", f"localhost:{self.port}"}
                    or (origin is not None and origin != f"http://{host}")
                    or headers.get("sec-fetch-site") in ("cross-site", "same-site")):
                await self._send_json(writer, 403, {"error": "forbidden"})
                return
            content_length = int(headers.get("content-length", "0"))
            if not 0 <= content_length <= 16384:
                raise ValueError("요청 크기가 올바르지 않습니다.")

            body_bytes = b""
            if content_length > 0:
                body_bytes = await asyncio.wait_for(reader.readexactly(content_length), timeout=5.0)

            if method == "POST":
                if headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
                    raise ValueError("JSON 요청이 필요합니다.")
                data = json.loads(body_bytes)
                if not isinstance(data, dict):
                    raise ValueError("JSON 객체가 필요합니다.")
            if method == "GET" and path in ("/api/replays", "/api/healing"):
                await self._send_json(writer, 200, {"items": await asyncio.to_thread(_artifact_index, path)})
                return
            if method == "GET" and (artifact := _artifact_file(path)):
                file, mime = artifact
                await self._send_bytes(writer, 200, mime, await asyncio.to_thread(file.read_bytes),
                                       replay=file.suffix == ".html")
                return

            if method == "GET" and path in ("/", "/index.html"):
                html_bytes = self._html_path.read_bytes()
                await self._send_bytes(writer, 200, "text/html; charset=utf-8", html_bytes)
                return

            if method == "GET" and path == "/api/state":
                snap = {
                    "status": LIVE_HUB.last_status,
                    "model": LIVE_HUB.last_model,
                    "vitals": LIVE_HUB.last_vitals,
                    "vitalsHistory": LIVE_HUB.vitals_history[-40:],
                    "logs": LIVE_HUB.recent_logs[-40:],
                }
                await self._send_json(writer, 200, snap)
                return

            if method == "POST" and path == "/api/speed":
                delay = max(0, min(2500, int(data.get("stepDelayMs", 550))))
                LIVE_HUB.step_delay_ms = delay
                LIVE_HUB.emit("status", {"stepDelayMs": delay})
                await self._send_json(writer, 200, {"ok": True, "stepDelayMs": delay})
                return

            if method == "POST" and path == "/api/intervene":
                ok, msg = LIVE_HUB.intervene(data)
                await self._send_json(writer, 200 if ok else 409, {"ok": ok, "message": msg})
                return

            if method == "POST" and path == "/api/run":
                if data.get("suite") not in ("nl", "models-all", "model", "perf", "os-e2e", "smoke",
                                             "mr-001", "ui", "track", "explore", "all"):
                    raise ValueError("지원하지 않는 주행입니다.")
                if data.get("target", "emulate") not in ("emulate", "adb"):
                    raise ValueError("지원하지 않는 대상입니다.")
                if data.get("modelSpec", "001") not in ("001", "002", "003", "004", "005", "006"):
                    raise ValueError("모델은 001~006 중에서 선택하세요.")
                ok, msg = LIVE_HUB.trigger_run(data)
                await self._send_json(writer, 200 if ok else 409, {"ok": ok, "message": msg})
                return

            if method == "GET" and path == "/events":
                await self._serve_sse(writer)
                return

            await self._send_json(writer, 404, {"error": "not_found"})
        except (asyncio.CancelledError, ConnectionError, asyncio.TimeoutError):
            pass
        except (ValueError, TypeError, OverflowError) as exc:
            await self._send_json(writer, 400, {"ok": False, "message": str(exc)})
        except Exception:  # noqa: BLE001
            pass
        finally:
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    async def _send_bytes(
        writer: asyncio.StreamWriter, status: int, content_type: str, body: bytes, *, replay: bool = False
    ) -> None:
        reason = {200: "OK", 400: "Bad Request", 403: "Forbidden", 404: "Not Found", 409: "Conflict"}[status]
        # Keep the replay scrubber functional while isolating it from dashboard APIs.
        policy = "connect-src 'none'; form-action 'none'; " if replay else ""
        hdr = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(body)}\r\n"
            "X-Content-Type-Options: nosniff\r\n"
            f"Content-Security-Policy: {policy}default-src 'self'; img-src 'self' data:; "
            "script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'\r\n"
            "Cache-Control: no-store\r\n"
            "Connection: close\r\n\r\n"
        ).encode("utf-8")
        writer.write(hdr + body)
        await writer.drain()

    async def _send_json(
        self, writer: asyncio.StreamWriter, status: int, obj: dict[str, Any]
    ) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        await self._send_bytes(writer, status, "application/json; charset=utf-8", raw)

    @staticmethod
    async def _serve_sse(writer: asyncio.StreamWriter) -> None:
        hdr = (
            "HTTP/1.1 200 OK\r\n"
            "Content-Type: text/event-stream; charset=utf-8\r\n"
            "Cache-Control: no-cache, no-store\r\n"
            "Connection: keep-alive\r\n"
            "X-Accel-Buffering: no\r\n\r\n"
        ).encode("utf-8")
        writer.write(hdr)
        await writer.drain()

        q = LIVE_HUB.subscribe()
        try:
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=12.0)
                    chunk = f"data: {json.dumps(msg, ensure_ascii=False)}\n\n".encode("utf-8")
                    writer.write(chunk)
                    await writer.drain()
                except asyncio.TimeoutError:
                    writer.write(b": keepalive\n\n")
                    await writer.drain()
        finally:
            LIVE_HUB.unsubscribe(q)
