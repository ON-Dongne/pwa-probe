"""
토스 네뷸라(Nebula)식 Android OS 네이티브 레이어(UiAutomation 접근성 트리) Stateless 제어기.

Chrome CDP가 닿지 못하는 브라우저 바깥의 안드로이드 시스템 UI:
  - OS 위치/알림 권한 다이얼로그 (com.android.permissioncontroller / Samsung OneUI / Chrome 사이트 권한 시트)
  - Chrome 최초 실행 온보딩 화면
  - PWA '홈 화면에 추가 / 앱 설치' OS 바텀시트
를 Appium(waitForIdle 지연) 없이 `adb uiautomator dump` + `adb shell input tap` 단발 호출로 제어한다.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any
import xml.etree.ElementTree as ET

from .adb_bridge import AdbBridge

_BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")

ALLOW_KEYWORDS = (
    "앱 사용 중에만 허용",
    "사용 중에만 허용",
    "이번만 허용",
    "허용",
    "While using the app",
    "Only this time",
    "Allow",
)
ALLOW_RESOURCE_IDS = (
    "permission_allow_foreground_only_button",
    "permission_allow_one_time_button",
    "permission_allow_button",
    "positive_button",
)

DENY_KEYWORDS = (
    "허용 안함",
    "허용 안 함",
    "거부",
    "차단",
    "Don't allow",
    "Deny",
    "Block",
)
DENY_RESOURCE_IDS = (
    "permission_deny_button",
    "permission_deny_and_dont_ask_again_button",
    "negative_button",
)

CHROME_ONBOARDING_IDS = (
    "signin_fre_dismiss_button",
    "terms_accept",
    "negative_button",
    "ack_button",
)
CHROME_ONBOARDING_TEXTS = (
    "계정 없이 사용",
    "사용 안함",
    "사용 안 함",
    "동의 및 계속",
    "건너뛰기",
    "나중에",
    "Use without an account",
    "Accept & continue",
    "No thanks",
    "Got it",
)


@dataclass
class OSAXNode:
    package: str
    cls: str
    resource_id: str
    text: str
    content_desc: str
    clickable: bool
    enabled: bool
    bounds: tuple[int, int, int, int]

    @property
    def center(self) -> tuple[int, int]:
        x1, y1, x2, y2 = self.bounds
        return ((x1 + x2) // 2, (y1 + y2) // 2)

    @property
    def label(self) -> str:
        return self.text or self.content_desc or self.resource_id.split("/")[-1]


class AndroidUIAutomator:
    """Appium 없는 경량 Android OS 접근성 트리(uiautomator) 파서 및 터치 실행기."""

    def __init__(self, adb: AdbBridge) -> None:
        self.adb = adb

    def dump_nodes(self) -> list[OSAXNode]:
        dev = self.adb.pick_ready_device()
        remote_xml = "/sdcard/__ond_probe_uidump.xml"
        self.adb._run(["shell", "uiautomator", "dump", remote_xml], serial=dev.serial, timeout=8.0)
        cat = self.adb._run(["exec-out", "cat", remote_xml], serial=dev.serial, timeout=6.0)
        xml_text = (cat.stdout or "").strip()
        idx = xml_text.find("<?xml")
        if idx > 0:
            xml_text = xml_text[idx:]
        if not xml_text.startswith("<?xml") and "<hierarchy" not in xml_text:
            return []

        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            return []

        nodes: list[OSAXNode] = []
        for elem in root.iter("node"):
            m = _BOUNDS_RE.match(elem.attrib.get("bounds", ""))
            if not m:
                continue
            b = (int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4)))
            if b[2] <= b[0] or b[3] <= b[1]:
                continue
            nodes.append(
                OSAXNode(
                    package=elem.attrib.get("package", ""),
                    cls=elem.attrib.get("class", ""),
                    resource_id=elem.attrib.get("resource-id", ""),
                    text=elem.attrib.get("text", "").strip(),
                    content_desc=elem.attrib.get("content-desc", "").strip(),
                    clickable=elem.attrib.get("clickable") == "true",
                    enabled=elem.attrib.get("enabled", "true") == "true",
                    bounds=b,
                )
            )
        return nodes

    def tap(self, x: int, y: int, *, label: str = "", matched_by: str = "") -> None:
        dev = self.adb.pick_ready_device()
        try:
            from .live_hub import LIVE_HUB

            if LIVE_HUB.enabled:
                LIVE_HUB.emit(
                    "tap",
                    {
                        "layer": "android-os",
                        "role": "os-native",
                        "name": label or matched_by or "OS UI Tap",
                        "x": x,
                        "y": y,
                        "vw": 1080.0,
                        "vh": 2400.0,
                    },
                )
                LIVE_HUB.log(
                    "OS-UIAUTO",
                    f"Android OS 네이티브 터치: '{label or matched_by}'",
                    level="os",
                    detail=f"adb input tap {x} {y}",
                )
        except Exception:  # noqa: BLE001
            pass
        self.adb._run(["shell", "input", "tap", str(x), str(y)], serial=dev.serial, timeout=5.0)

    def find_and_tap(
        self,
        *,
        resource_ids: tuple[str, ...] = (),
        texts: tuple[str, ...] = (),
        text_contains: str | None = None,
        packages: tuple[str, ...] | None = None,
    ) -> dict[str, Any] | None:
        nodes = self.dump_nodes()
        if packages:
            nodes = [n for n in nodes if any(p in n.package for p in packages)]

        # 1순위: resource-id 정확 매칭
        for rid in resource_ids:
            for n in nodes:
                if n.enabled and rid in n.resource_id:
                    cx, cy = n.center
                    self.tap(cx, cy, label=n.label, matched_by=f"resource-id:{rid}")
                    return {
                        "package": n.package,
                        "matchedBy": f"resource-id:{rid}",
                        "label": n.label,
                        "tap": [cx, cy],
                    }

        # 2순위: 표시 텍스트 / content-desc 정확 매칭
        for kw in texts:
            for n in nodes:
                if n.enabled and (n.text == kw or n.content_desc == kw):
                    cx, cy = n.center
                    self.tap(cx, cy, label=n.label, matched_by=f"text:{kw}")
                    return {
                        "package": n.package,
                        "matchedBy": f"text:{kw}",
                        "label": n.label,
                        "tap": [cx, cy],
                    }

        # 3순위: 부분 문자열 매칭
        if text_contains:
            for n in nodes:
                if n.enabled and (text_contains in n.text or text_contains in n.content_desc):
                    cx, cy = n.center
                    self.tap(cx, cy, label=n.label, matched_by=f"contains:{text_contains}")
                    return {
                        "package": n.package,
                        "matchedBy": f"contains:{text_contains}",
                        "label": n.label,
                        "tap": [cx, cy],
                    }

        return None

    def handle_os_permission(self, *, allow: bool = True) -> dict[str, Any]:
        """안드로이드 시스템(permissioncontroller) 또는 Chrome 네이티브 위치/알림 권한 팝업을 자동 승인/거부한다."""
        # Android 12+ 정확한 위치(Fine Location) 라디오가 있으면 먼저 선택해 정밀 GPS를 보장한다
        nodes = self.dump_nodes()
        for n in nodes:
            if allow and n.enabled and "permission_location_accuracy_radio_fine" in n.resource_id:
                cx, cy = n.center
                self.tap(cx, cy)
                break

        res = self.find_and_tap(
            resource_ids=ALLOW_RESOURCE_IDS if allow else DENY_RESOURCE_IDS,
            texts=ALLOW_KEYWORDS if allow else DENY_KEYWORDS,
        )
        return {"handled": res is not None, "allow": allow, "detail": res}

    def dismiss_chrome_onboarding(self) -> dict[str, Any]:
        """Chrome 최초 실행 시 약관/계정 동기화 안내가 남아 있으면 자동으로 닫는다."""
        res = self.find_and_tap(
            resource_ids=CHROME_ONBOARDING_IDS,
            texts=CHROME_ONBOARDING_TEXTS,
            packages=("com.android.chrome",),
        )
        return {"dismissed": res is not None, "detail": res}

    def dump_pretty(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for n in self.dump_nodes():
            if not (n.clickable or n.text or n.content_desc):
                continue
            out.append(
                {
                    "package": n.package,
                    "class": n.cls.split(".")[-1],
                    "resource_id": n.resource_id.split("/")[-1],
                    "text": n.text,
                    "content_desc": n.content_desc,
                    "clickable": n.clickable,
                    "center": list(n.center),
                }
            )
        return out
