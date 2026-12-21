from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
import re
from typing import Any

PROBE_ROOT = Path(__file__).resolve().parent.parent
FINALPROJECT_ROOT = PROBE_ROOT.parent
FRONTEND_DIR = FINALPROJECT_ROOT / "frontend"
BACKEND_DIR = FINALPROJECT_ROOT / "backend"
ARTIFACT_DIR = FINALPROJECT_ROOT / "artifact"
REPORTS_DIR = PROBE_ROOT / "reports"
LOCAL_TOOLS_DIR = PROBE_ROOT / ".tools"

# 모바일/데스크톱 뷰포트 프로필 (CLAUDE.md 360px 기준 + 소형 화면 스트레스 + 관리자 PC)
DEVICE_PROFILES: dict[str, dict[str, Any]] = {
    "galaxy-s23": {
        "label": "Galaxy S23 (360x800 · ON동네 기본 기준)",
        "viewport": {"width": 360, "height": 800},
        "device_scale_factor": 3,
        "is_mobile": True,
        "has_touch": True,
        "user_agent": (
            "Mozilla/5.0 (Linux; Android 14; SM-S911N) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Mobile Safari/537.36"
        ),
    },
    "compact-360": {
        "label": "Compact Android (360x640 · 주소창/하단바 겹침 스트레스)",
        "viewport": {"width": 360, "height": 640},
        "device_scale_factor": 3,
        "is_mobile": True,
        "has_touch": True,
        "user_agent": (
            "Mozilla/5.0 (Linux; Android 13; SM-G991N) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Mobile Safari/537.36"
        ),
    },
    "desktop-admin": {
        "label": "Desktop Admin (1280x800 · 관제/모의발령 화면)",
        "viewport": {"width": 1280, "height": 800},
        "device_scale_factor": 1,
        "is_mobile": False,
        "has_touch": False,
        "user_agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
    },
}

# 헌법 III 비식별 마스킹 패턴 (원좌표·JWT·인증키가 로그나 테스트 증거에 남지 않도록 보호)
_COORD_LAT_RE = re.compile(r"(?<![\d.])3[3-9]\.\d{3,8}(?![\d.])")
_COORD_LNG_RE = re.compile(r"(?<![\d.])12[4-9]\.\d{3,8}(?![\d.])")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}")
_API_KEY_RE = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|KakaoAK\s+[A-Za-z0-9]{16,})\b")

SEVERITY_ORDER = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3, "INFO": 4}


def redact_sensitive(text: str | None) -> str:
    """헌법 III 준수: 리포트·증거 저장 전 좌표·토큰·인증키를 마스킹한다."""
    if not text:
        return ""
    out = _JWT_RE.sub("[REDACTED_JWT]", str(text))
    out = _BEARER_RE.sub("Bearer [REDACTED_TOKEN]", out)
    out = _API_KEY_RE.sub("[REDACTED_KEY]", out)
    out = _COORD_LAT_RE.sub("[LAT_REDACTED]", out)
    out = _COORD_LNG_RE.sub("[LNG_REDACTED]", out)
    return out


def detect_privacy_leaks(text: str) -> list[str]:
    """콘솔 로그·오류 메시지에 민감 정보가 노출됐는지 종류만 반환한다."""
    if not text:
        return []
    kinds: list[str] = []
    if _COORD_LAT_RE.search(text) or _COORD_LNG_RE.search(text):
        kinds.append("RAW_COORDINATE")
    if _JWT_RE.search(text) or _BEARER_RE.search(text):
        kinds.append("AUTH_TOKEN")
    if _API_KEY_RE.search(text):
        kinds.append("API_SECRET_KEY")
    return kinds


@dataclass
class Finding:
    id: str
    category: str  # UI | A11Y | TRACK | PERF | PWA | MBT | PRIVACY
    severity: str  # CRITICAL | HIGH | MEDIUM | LOW | INFO
    route: str
    title: str
    detail: str
    evidence: dict[str, Any] = field(default_factory=dict)
    spec_ref: str = ""
    suggestion: str = ""

    def to_safe_dict(self) -> dict[str, Any]:
        raw = asdict(self)
        return _redact_obj(raw)


def _redact_obj(value: Any) -> Any:
    if isinstance(value, str):
        return redact_sensitive(value)
    if isinstance(value, list):
        return [_redact_obj(v) for v in value]
    if isinstance(value, dict):
        return {k: _redact_obj(v) for k, v in value.items()}
    return value
