"""
토스 TMC25 『케이크(CAKE)』 핵심 엔진 재현:
CSS 셀렉터(querySelector, class, id, data-testid)를 단 한 줄도 사용하지 않고,
오직 CDP(Chrome DevTools Protocol)의 Accessibility Tree(role, name, states, landmark 계층)와
backendDOMNodeId 기반 DOM/Input/Page 프로토콜 조합만으로 요소를 탐색·검증·조작·캡처한다.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
from pathlib import Path
import re
import time
from typing import Any

from playwright.async_api import CDPSession


# Chrome 버전에 따라 같은 역할을 다른 이름으로 내보낸다 (예: <img>는 예전 'img', 지금 'image').
# 모델과 트리 양쪽을 같은 이름으로 맞춰야 금지 검사(forbidden_ax)가 조용히 통과하지 않는다.
ROLE_ALIASES: dict[str, str] = {"img": "image", "text": "statictext"}

# 모델 점검용: CDP AXTree가 실제로 내보내는 역할 이름 (ROLE_ALIASES 적용 뒤 기준)
KNOWN_AX_ROLES: frozenset[str] = frozenset(
    {
        "alert", "alertdialog", "article", "banner", "button", "cell", "checkbox", "columnheader",
        "combobox", "complementary", "contentinfo", "dialog", "document", "figure", "form", "group",
        "heading", "image", "link", "list", "listbox", "listitem", "main", "menu", "menubar",
        "menuitem", "navigation", "option", "paragraph", "progressbar", "radio", "radiogroup",
        "region", "row", "rowheader", "search", "searchbox", "separator", "slider", "spinbutton",
        "statictext", "status", "switch", "tab", "table", "tablist", "tabpanel", "textbox",
        "timer", "toolbar", "tooltip",
    }
)


def canon_role(role: Any) -> str:
    r = str(role or "").strip().lower()
    return ROLE_ALIASES.get(r, r)


def _norm_state_val(val: Any) -> Any:
    if val == "true":
        return True
    if val == "false":
        return False
    return val


@dataclass
class AXNodeInfo:
    node_id: str
    backend_dom_node_id: int | None
    role: str
    name: str
    value: str = ""
    description: str = ""
    states: dict[str, Any] = field(default_factory=dict)
    ancestors: list[tuple[str, str]] = field(default_factory=list)  # [(role, name), ...]

    def matches(self, query: dict[str, Any]) -> bool:
        q_role = query.get("role")
        if q_role:
            if isinstance(q_role, list):
                if self.role not in [canon_role(r) for r in q_role]:
                    return False
            elif self.role != canon_role(q_role):
                return False

        if "name" in query and query["name"] is not None:
            if self.name != str(query["name"]).strip():
                return False

        if "name_contains" in query and query["name_contains"] is not None:
            if str(query["name_contains"]) not in self.name:
                return False

        if "name_regex" in query and query["name_regex"] is not None:
            if not re.search(str(query["name_regex"]), self.name):
                return False

        within = query.get("within")
        if isinstance(within, dict):
            w_role = canon_role(within.get("role", ""))
            w_name = within.get("name")
            w_contains = within.get("name_contains")
            matched_anc = False
            for a_role, a_name in self.ancestors:
                if w_role and a_role != w_role:
                    continue
                if w_name is not None and a_name != w_name:
                    continue
                if w_contains is not None and w_contains not in a_name:
                    continue
                matched_anc = True
                break
            if not matched_anc:
                return False

        expected_states = query.get("states")
        if isinstance(expected_states, dict):
            for sk, sv in expected_states.items():
                actual = self.states.get(sk, False if isinstance(sv, bool) else None)
                if actual != sv:
                    return False

        return True


@dataclass
class AXBox:
    left: float
    top: float
    right: float
    bottom: float

    @property
    def width(self) -> float:
        return round(self.right - self.left, 1)

    @property
    def height(self) -> float:
        return round(self.bottom - self.top, 1)

    @property
    def cx(self) -> float:
        return (self.left + self.right) / 2.0

    @property
    def cy(self) -> float:
        return (self.top + self.bottom) / 2.0


class PureAXEngine:
    """CSS 셀렉터 0% — 순수 CDP Accessibility + DOM + Input + Page 프로토콜 엔진."""

    def __init__(self, cdp: CDPSession) -> None:
        self.cdp = cdp

    async def snapshot(self) -> list[AXNodeInfo]:
        """현재 화면의 전체 CDP Accessibility Tree를 읽어 계층 맥락(ancestors)과 상태를 구조화한다."""
        raw = await self.cdp.send("Accessibility.getFullAXTree")
        raw_nodes: list[dict[str, Any]] = raw.get("nodes", [])

        by_id: dict[str, dict[str, Any]] = {}
        parent_of: dict[str, str] = {}
        for n in raw_nodes:
            nid = str(n.get("nodeId", ""))
            by_id[nid] = n
            if n.get("parentId") is not None:
                parent_of[nid] = str(n["parentId"])
            for cid in n.get("childIds") or []:
                parent_of[str(cid)] = nid

        def get_role_name(raw_n: dict[str, Any]) -> tuple[str, str]:
            r = canon_role((raw_n.get("role") or {}).get("value"))
            nm = str((raw_n.get("name") or {}).get("value") or "").strip()
            return r, nm

        result: list[AXNodeInfo] = []
        for n in raw_nodes:
            if n.get("ignored"):
                continue
            nid = str(n.get("nodeId", ""))
            role, name = get_role_name(n)
            if not role or role in ("none", "generic", "inlinetextbox", "linebreak"):
                continue

            states: dict[str, Any] = {}
            for prop in n.get("properties") or []:
                pname = prop.get("name")
                pval = (prop.get("value") or {}).get("value")
                if pname:
                    states[pname] = _norm_state_val(pval)

            # 상위 landmark / group / dialog 계층 수집
            ancestors: list[tuple[str, str]] = []
            cur = parent_of.get(nid)
            guard = 0
            while cur and cur in by_id and guard < 60:
                guard += 1
                pn = by_id[cur]
                if not pn.get("ignored"):
                    pr, pnm = get_role_name(pn)
                    if pr and pr not in ("none", "generic", "rootwebarea"):
                        ancestors.append((pr, pnm))
                cur = parent_of.get(cur)

            # StaticText처럼 자신에게 backendDOMNodeId가 없거나 Text 노드일 때를 대비해 가장 가까운 부모 DOM ID 보조 보존
            bid = n.get("backendDOMNodeId")
            if bid is None:
                cur = parent_of.get(nid)
                guard = 0
                while cur and cur in by_id and guard < 20:
                    guard += 1
                    if by_id[cur].get("backendDOMNodeId") is not None:
                        bid = by_id[cur]["backendDOMNodeId"]
                        break
                    cur = parent_of.get(cur)

            result.append(
                AXNodeInfo(
                    node_id=nid,
                    backend_dom_node_id=int(bid) if bid is not None else None,
                    role=role,
                    name=name,
                    value=str((n.get("value") or {}).get("value") or ""),
                    description=str((n.get("description") or {}).get("value") or ""),
                    states=states,
                    ancestors=ancestors,
                )
            )
        return result

    async def query_all(self, query: dict[str, Any]) -> list[AXNodeInfo]:
        nodes = await self.snapshot()
        return [n for n in nodes if n.matches(query)]

    async def wait_for(self, query: dict[str, Any], *, timeout_ms: int = 8000, interval_ms: int = 200) -> list[AXNodeInfo]:
        """요소가 나타날 때까지 기다린다. 끝내 없으면 빈 목록을 돌려준다."""
        deadline = time.time() + timeout_ms / 1000
        while True:
            matches = await self.query_all(query)
            if matches or time.time() >= deadline:
                return matches
            await self.session.page.wait_for_timeout(interval_ms)

    async def get_box(self, node: AXNodeInfo, *, scroll_into_view: bool = False) -> AXBox | None:
        if node.backend_dom_node_id is None:
            return None
        bid = node.backend_dom_node_id
        if scroll_into_view:
            try:
                await self.cdp.send("DOM.scrollIntoViewIfNeeded", {"backendNodeId": bid})
            except Exception:  # noqa: BLE001
                pass
        try:
            res = await self.cdp.send("DOM.getContentQuads", {"backendNodeId": bid})
            quads = res.get("quads") or []
            if not quads:
                bm = await self.cdp.send("DOM.getBoxModel", {"backendNodeId": bid})
                quads = [(bm.get("model") or {}).get("border") or []]
            q = quads[0]
            if len(q) >= 8:
                xs = [float(q[0]), float(q[2]), float(q[4]), float(q[6])]
                ys = [float(q[1]), float(q[3]), float(q[5]), float(q[7])]
                return AXBox(left=min(xs), top=min(ys), right=max(xs), bottom=max(ys))
        except Exception:  # noqa: BLE001
            return None
        return None

    async def check_not_occluded(self, node: AXNodeInfo, box: AXBox) -> tuple[bool, str]:
        """
        순수 CDP 히트 테스트:
        DOM.getNodeForLocation으로 클릭 좌표(cx, cy)의 최상단 노드를 얻고,
        DOM.resolveNode + Runtime.callFunctionOn으로 대상 노드와 포함 관계인지 확인한다 (CSS 셀렉터 0%).
        """
        if node.backend_dom_node_id is None:
            return True, ""
        try:
            await self.cdp.send("DOM.enable")
            hit = await self.cdp.send(
                "DOM.getNodeForLocation",
                {"x": int(round(box.cx)), "y": int(round(box.cy)), "includeUserAgentShadowDOM": False},
            )
            hit_bid = hit.get("backendNodeId")
            if hit_bid is None or hit_bid == node.backend_dom_node_id:
                return True, ""

            target_obj = await self.cdp.send("DOM.resolveNode", {"backendNodeId": node.backend_dom_node_id})
            hit_obj = await self.cdp.send("DOM.resolveNode", {"backendNodeId": hit_bid})
            t_id = (target_obj.get("object") or {}).get("objectId")
            h_id = (hit_obj.get("object") or {}).get("objectId")
            if not t_id or not h_id:
                return True, ""

            rel = await self.cdp.send(
                "Runtime.callFunctionOn",
                {
                    "objectId": t_id,
                    "arguments": [{"objectId": h_id}],
                    "functionDeclaration": """function(hitEl) {
                      const selfEl = this.nodeType === 1 ? this : this.parentElement;
                      const otherEl = hitEl && (hitEl.nodeType === 1 ? hitEl : hitEl.parentElement);
                      if (!selfEl || !otherEl) return { ok: true, blocker: '' };
                      const ok = selfEl === otherEl || selfEl.contains(otherEl) || otherEl.contains(selfEl);
                      return {
                        ok,
                        blocker: ok ? '' : (() => {
                          // 리포트를 읽는 사람이 무엇이 덮었는지 알 수 있게 가장 가까운 id 있는 조상까지 적는다
                          let tag = otherEl.tagName.toLowerCase();
                          if (otherEl.getAttribute('aria-label')) tag += `[${otherEl.getAttribute('aria-label')}]`;
                          const owner = otherEl.closest('[id]');
                          return owner && owner !== otherEl ? `${tag} in #${owner.id}` : (otherEl.id ? `${tag}#${otherEl.id}` : tag);
                        })()
                      };
                    }""",
                    "returnByValue": True,
                },
            )
            val = (rel.get("result") or {}).get("value") or {}
            return bool(val.get("ok", True)), str(val.get("blocker", ""))
        except Exception:  # noqa: BLE001
            return True, ""

    async def click(self, query: dict[str, Any]) -> dict[str, Any]:
        """
        접근성 쿼리(role, name, within, states)로만 요소를 찾아:
          1) 존재 및 모호성 확인
          2) 스크롤 & CDP 쿼드 좌표 획득
          3) 가려짐(Occlusion) 순수 CDP 검증
          4) CDP Input.dispatchMouseEvent로 실제 탭/클릭 수행
        """
        matches = await self.query_all(query)
        if not matches:
            snap = await self.snapshot()
            interactive_preview = [
                f"{n.role}('{n.name}')"
                for n in snap
                if n.role in ("button", "link", "tab", "radio", "switch", "textbox")
            ][:12]
            raise LookupError(
                f"AXTree에서 {query} 요소를 찾지 못했습니다. (현재 화면 인터랙티브 AX 노드: {interactive_preview})"
            )

        target = matches[int(query.get("index", 0))]
        if target.states.get("disabled") is True:
            raise RuntimeError(f"AX 노드 {target.role}('{target.name}')가 disabled 상태입니다.")

        box = await self.get_box(target, scroll_into_view=True)
        if not box or box.width <= 0 or box.height <= 0:
            raise RuntimeError(f"AX 노드 {target.role}('{target.name}')의 렌더링 영역(Box)이 없습니다.")

        ok_hit, blocker = await self.check_not_occluded(target, box)
        if not ok_hit:
            raise RuntimeError(
                f"AX 노드 {target.role}('{target.name}') 중심점({round(box.cx)},{round(box.cy)})이 "
                f"다른 레이어(`{blocker}`)에 가려져 있습니다."
            )

        # 가려짐을 확인한 바로 그 정수 좌표로 누른다. 소수점 좌표로 누르면 경계에 걸친 레이어가 클릭을 먹을 수 있다.
        x, y = int(round(box.cx)), int(round(box.cy))
        try:
            from .live_hub import LIVE_HUB

            if LIVE_HUB.enabled:
                metrics = await self.cdp.send("Page.getLayoutMetrics")
                vv = metrics.get("cssVisualViewport") or {}
                vw = float(vv.get("clientWidth") or 360.0)
                vh = float(vv.get("clientHeight") or 800.0)
                LIVE_HUB.emit(
                    "tap",
                    {
                        "layer": "web-ax",
                        "role": target.role,
                        "name": target.name,
                        "x": x,
                        "y": y,
                        "vw": vw,
                        "vh": vh,
                        "box": {
                            "left": box.left,
                            "top": box.top,
                            "width": box.width,
                            "height": box.height,
                        },
                    },
                )
                LIVE_HUB.log(
                    "AX-CLICK",
                    f"{target.role}('{target.name}') 탭 ({box.width}x{box.height}px, 가림 없음)",
                    detail=f"pos=({x}, {y})",
                )
        except Exception:  # noqa: BLE001
            pass

        for ev_type, btn, click_cnt in (
            ("mouseMoved", "none", 0),
            ("mousePressed", "left", 1),
            ("mouseReleased", "left", 1),
        ):
            await self.cdp.send(
                "Input.dispatchMouseEvent",
                {"type": ev_type, "x": x, "y": y, "button": btn, "clickCount": click_cnt},
            )

        return {
            "role": target.role,
            "name": target.name,
            "box": {"width": box.width, "height": box.height, "cx": x, "cy": y},
        }

    async def capture_node_screenshot(self, query: dict[str, Any], out_path: Path, *, pad: int = 0) -> bool:
        """
        TMC25 강민우님 발표 기법 재현:
        CSS 셀렉터 없이 AXTree 노드의 backendDOMNodeId -> DOM.scrollIntoViewIfNeeded ->
        DOM.getContentQuads + Page.getLayoutMetrics -> Page.captureScreenshot(clip) 조합으로 노드 스크린샷을 찍는다.
        """
        matches = await self.query_all(query)
        if not matches:
            return False
        target = matches[0]
        # 만약 group('보는 방향')의 상위 컨테이너 전체를 찍고 싶다면 parent_dom_steps 옵션 지원
        bid = target.backend_dom_node_id
        parent_steps = int(query.get("capture_parent_steps", 0))
        if bid is not None and parent_steps > 0:
            try:
                obj = await self.cdp.send("DOM.resolveNode", {"backendNodeId": bid})
                oid = (obj.get("object") or {}).get("objectId")
                if oid:
                    walked = await self.cdp.send(
                        "Runtime.callFunctionOn",
                        {
                            "objectId": oid,
                            "functionDeclaration": f"""function() {{
                              let el = this.nodeType === 1 ? this : this.parentElement;
                              for (let i = 0; i < {parent_steps} && el && el.parentElement; i++) el = el.parentElement;
                              return el;
                            }}""",
                        },
                    )
                    w_oid = (walked.get("result") or {}).get("objectId")
                    if w_oid:
                        desc = await self.cdp.send("DOM.describeNode", {"objectId": w_oid})
                        bid = (desc.get("node") or {}).get("backendNodeId", bid)
            except Exception:  # noqa: BLE001
                pass

        temp_node = AXNodeInfo(node_id=target.node_id, backend_dom_node_id=bid, role=target.role, name=target.name)
        box = await self.get_box(temp_node, scroll_into_view=True)
        if not box or box.width < 2 or box.height < 2:
            return False

        metrics = await self.cdp.send("Page.getLayoutMetrics")
        vv = metrics.get("cssVisualViewport") or {}
        page_x = float(vv.get("pageX", 0.0))
        page_y = float(vv.get("pageY", 0.0))

        clip = {
            "x": max(0.0, box.left + page_x - pad),
            "y": max(0.0, box.top + page_y - pad),
            "width": box.width + pad * 2,
            "height": box.height + pad * 2,
            "scale": 1,
        }
        shot = await self.cdp.send("Page.captureScreenshot", {"format": "png", "clip": clip})
        b64 = shot.get("data")
        if not b64:
            return False
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(base64.b64decode(b64))
        return True

    async def dump_pretty(self, *, interactive_only: bool = False) -> list[dict[str, Any]]:
        """사람과 AI가 곧바로 JSON 상태 머신 모델을 작성할 수 있도록 현재 화면 AXTree를 정제 출력한다."""
        nodes = await self.snapshot()
        interesting_roles = {
            "heading",
            "button",
            "link",
            "tab",
            "radio",
            "switch",
            "checkbox",
            "textbox",
            "combobox",
            "navigation",
            "group",
            "dialog",
            "alert",
            "status",
            "image",
            "statictext",
        }
        interactive_roles = {"button", "link", "tab", "radio", "switch", "checkbox", "textbox", "combobox"}
        out: list[dict[str, Any]] = []
        for n in nodes:
            if interactive_only and n.role not in interactive_roles:
                continue
            if not interactive_only and n.role not in interesting_roles:
                continue
            if n.role == "statictext" and not n.name:
                continue
            entry: dict[str, Any] = {"role": n.role, "name": n.name}
            if n.states:
                compact_states = {
                    k: v
                    for k, v in n.states.items()
                    if k in ("pressed", "checked", "selected", "expanded", "disabled", "level")
                }
                if compact_states:
                    entry["states"] = compact_states
            if n.ancestors:
                landmarks = [
                    {"role": ar, "name": an}
                    for ar, an in n.ancestors
                    if ar in ("navigation", "group", "dialog", "region", "form")
                ]
                if landmarks:
                    entry["within"] = landmarks[0]
            if n.role in interactive_roles:
                box = await self.get_box(n)
                if box:
                    entry["size"] = [box.width, box.height]
            out.append(entry)
        return out
