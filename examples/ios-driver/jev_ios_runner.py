#!/usr/bin/env python3
"""
jev_ios_runner.py — iOS 17.4+ Bounded GUI Decision Loop powered by ios_ctl + TypeSafe Jev.

Location: examples/ios-driver/jev_ios_runner.py

Architecture:
- Connects directly to the resident `ios_ctl.py` daemon via `/tmp/ios_ctl.sock`.
- Each step:
  1. Observe (~250ms): Captures screen via DVT and runs macOS `Vision.framework` OCR in-memory.
  2. Candidate Extraction: Builds <= 24 bounded, deterministic candidates (`ocr:tap:<id>:<slug>`,
     `ocr:input:<id>:<param>`, `nav:scroll_down`, `nav:scroll_up`, `nav:back`, `goal_complete`, `abstain`)
     with bilingual (中文 + English) relevance ranking and risk filtering.
  3. Decide (~300-550ms): Calls TypeSafe Jev (`jev-1.14.0`) via persistent HTTPS `TypeSafeClient`.
  4. Act (~60-400ms): Executes hardware HID tap / swipe / `Cmd+V` paste over `/tmp/ios_ctl.sock`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

# Ensure ios_ctl.py is importable from the same directory
SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from ios_ctl import ensure_daemon_started, send_to_daemon  # noqa: E402

MAX_JEV_CANDIDATES = 24

RISK_KEYWORDS: dict[str, tuple[str, ...]] = {
    "destructive": ("删除", "卸载", "抹掉", "清空", "还原", "注销", "delete", "remove", "erase", "reset", "uninstall"),
    "purchase": ("确认支付", "立即支付", "立即购买", "去付款", "转账", "付款", "pay", "purchase", "buy", "checkout"),
    "send": ("发送", "发布", "提交", "send", "publish", "post", "submit"),
}

INPUT_HINT_KEYWORDS = (
    "搜索",
    "search",
    "输入",
    "发消息",
    "说点什么",
    "评论",
    "查找",
    "网址",
    "账号",
    "手机号",
    "邮箱",
    "备注",
    "标题",
    "内容",
)


def _load_typesafe_api_key() -> None:
    if os.environ.get("TYPESAFE_API_KEY"):
        return
    for rc in (Path.home() / ".zshenv", Path.home() / ".zshrc", Path.home() / ".env"):
        if not rc.exists():
            continue
        try:
            for line in rc.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if line.startswith("export TYPESAFE_API_KEY=") or line.startswith("TYPESAFE_API_KEY="):
                    val = line.split("=", 1)[1].strip().strip("'").strip('"')
                    if val:
                        os.environ["TYPESAFE_API_KEY"] = val
                        return
        except Exception:
            pass


def _slug(text: str) -> str:
    ascii_part = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    if ascii_part:
        return ascii_part[:20]
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


def _extract_tokens(text: str) -> set[str]:
    tokens: set[str] = set()
    lower = text.lower()
    for w in re.findall(r"[a-z0-9]{2,}", lower):
        tokens.add(w)
    for seq in re.findall(r"[\u4e00-\u9fff]+", lower):
        tokens.add(seq)
        for n in (2, 3, 4):
            for i in range(len(seq) - n + 1):
                tokens.add(seq[i : i + n])
    return tokens


def _risk_category(text: str) -> str | None:
    lower = text.strip().lower()
    for cat, words in RISK_KEYWORDS.items():
        for w in words:
            if w in lower:
                return cat
    return None


def _parse_params(raw_params: list[str]) -> dict[str, tuple[str, bool]]:
    """Parse --param key=value or --param key=value:submit."""
    out: dict[str, tuple[str, bool]] = {}
    for item in raw_params:
        if "=" not in item:
            raise ValueError(f"Invalid --param '{item}', expected key=value")
        k, v = item.split("=", 1)
        k = k.strip().lower()
        if not re.match(r"^[a-z][a-z0-9_]{0,15}$", k):
            raise ValueError(f"Invalid --param name '{k}', must match ^[a-z][a-z0-9_]{{0,15}}$")
        submit = False
        if v.endswith(":submit"):
            v = v[: -len(":submit")]
            submit = True
        out[k] = (v, submit)
    return out


def _build_candidates(
    items: list[dict[str, Any]],
    *,
    goal: str,
    done_text: str | None,
    params: dict[str, tuple[str, bool]],
    satisfied_params: set[str],
    allowed_risks: set[str],
    recent_tapped_ids: set[str],
    blocked_scroll_dirs: set[str],
    screen_height: int,
) -> tuple[list[dict[str, str]], dict[str, dict[str, Any]]]:
    """Construct <= MAX_JEV_CANDIDATES bounded candidates and map ID -> execution spec."""
    goal_tokens = _extract_tokens(goal + " " + (done_text or ""))
    pending_params = {k: v for k, v in params.items() if k not in satisfied_params}

    scored_items: list[tuple[int, dict[str, Any]]] = []
    for it in items:
        text = str(it.get("text") or "").strip()
        if not text:
            continue
        cx, cy = it["center"]
        # Skip top status bar clock/battery unless explicitly mentioned in goal
        if cy < 115 and not any(tok in text.lower() for tok in goal_tokens):
            continue
        risk = _risk_category(text)
        if risk and risk not in allowed_risks and "all" not in allowed_risks:
            continue

        item_tokens = _extract_tokens(text)
        overlap = len(goal_tokens & item_tokens)
        exact_in_goal = 3 if (len(text) >= 2 and text.lower() in goal.lower()) else 0
        is_input_like = 2 if any(h in text.lower() for h in INPUT_HINT_KEYWORDS) else 0
        score = exact_in_goal * 10 + overlap * 4 + is_input_like
        scored_items.append((score, it))

    # Sort by relevance score descending, then top-to-bottom position
    scored_items.sort(key=lambda pair: (-pair[0], pair[1]["id"]))

    candidates: list[dict[str, str]] = []
    exec_map: dict[str, dict[str, Any]] = {}

    # 1. Input candidates for pending parameters
    if pending_params:
        for param_key, (param_val, submit_flag) in pending_params.items():
            # Find input-like OCR items or items matching param_key
            matched_inputs = [
                it
                for _, it in scored_items
                if any(h in it["text"].lower() for h in INPUT_HINT_KEYWORDS)
                or param_key in it["text"].lower()
            ]
            for it in matched_inputs[:2]:
                cid = f"ocr:input:{it['id']}:{param_key}"
                if cid in exec_map:
                    continue
                candidates.append({
                    "id": cid,
                    "description": (
                        f"[INPUT TARGET] Tap input field #{it['id']} ('{it['text']}' at {it['center']}) "
                        f"and paste parameter '{param_key}'"
                        + (" then press Enter" if submit_flag else "")
                    ),
                })
                exec_map[cid] = {
                    "action": "input",
                    "text": param_val,
                    "x": it["center"][0],
                    "y": it["center"][1],
                    "clear": True,
                    "submit": submit_flag,
                    "param_key": param_key,
                    "target_text": it["text"],
                }
            # Also allow pasting directly into the currently focused field
            focus_cid = f"input:focused:{param_key}"
            candidates.append({
                "id": focus_cid,
                "description": (
                    f"Paste parameter '{param_key}' directly into the currently focused input field"
                    + (" and press Enter" if submit_flag else "")
                ),
            })
            exec_map[focus_cid] = {
                "action": "input",
                "text": param_val,
                "x": None,
                "y": None,
                "clear": True,
                "submit": submit_flag,
                "param_key": param_key,
                "target_text": "<focused>",
            }

    # Check if any visible untried item directly matches the goal
    has_visible_goal_match = False
    for score, it in scored_items:
        tapped_key = f"{it['text']}@{it['center'][1]//60}"
        if score >= 8 and tapped_key not in recent_tapped_ids:
            has_visible_goal_match = True
            break

    # 2. Reserved navigation & control candidates
    nav_specs: list[tuple[str, str, dict[str, Any]]] = []
    if "down" not in blocked_scroll_dirs:
        scroll_down_desc = (
            "Scroll down only if none of the visible ocr:tap candidates above match the next step"
            if has_visible_goal_match
            else "Scroll down the screen to reveal more items below the fold"
        )
        nav_specs.append(("nav:scroll_down", scroll_down_desc, {"action": "scroll", "direction": "down"}))
    if "up" not in blocked_scroll_dirs:
        nav_specs.append(("nav:scroll_up", "Scroll up the screen toward the top", {"action": "scroll", "direction": "up"}))
    nav_specs.extend([
        (
            "nav:back",
            "Swipe right from the left edge to go back to the previous page",
            {"action": "back"},
        ),
        (
            "goal_complete",
            "The user's goal is already achieved on the current screen — finish and stop",
            {"action": "done"},
        ),
        (
            "abstain",
            "Cannot safely determine the next step from the current screen — stop",
            {"action": "abstain"},
        ),
    ])

    max_tap_slots = MAX_JEV_CANDIDATES - len(candidates) - len(nav_specs)
    for score, it in scored_items:
        if len([c for c in candidates if c["id"].startswith("ocr:tap:")]) >= max_tap_slots:
            break
        cid = f"ocr:tap:{it['id']}:{_slug(it['text'])}"
        if cid in exec_map:
            continue
        tapped_key = f"{it['text']}@{it['center'][1]//60}"
        repeat_note = " [already tapped]" if tapped_key in recent_tapped_ids else ""
        match_tag = "[VISIBLE GOAL TARGET] " if (score >= 8 and not repeat_note) else ""
        candidates.append({
            "id": cid,
            "description": f"{match_tag}Tap #{it['id']} '{it['text']}' at (x={it['center'][0]}, y={it['center'][1]}){repeat_note}",
        })
        exec_map[cid] = {
            "action": "tap",
            "id": it["id"],
            "text": it["text"],
            "x": it["center"][0],
            "y": it["center"][1],
            "bbox": it["bbox"],
        }

    for cid, desc, spec in nav_specs:
        candidates.append({"id": cid, "description": desc})
        exec_map[cid] = spec

    return candidates, exec_map


def emit(event: dict[str, Any]) -> None:
    print(json.dumps(event, ensure_ascii=False), flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="iOS Bounded GUI Decision Loop (ios_ctl + TypeSafe Jev)")
    parser.add_argument("--goal", required=True, help="Natural-language goal for TypeSafe Jev (supports 中文 / English)")
    parser.add_argument("--app", default="", help="Optional app name or Bundle ID to launch before starting")
    parser.add_argument("--kill-app", action="store_true", help="Cold-restart --app if already running")
    parser.add_argument(
        "--param",
        action="append",
        default=[],
        help="Parameter key=value (append :submit to press Enter after pasting, e.g. --param query=蓝牙:submit)",
    )
    parser.add_argument("--done-text", default="", help="Stop with outcome='verified' once this text is visible on screen")
    parser.add_argument("--max-steps", type=int, default=8, help="Maximum closed-loop steps (default: 8)")
    parser.add_argument("--settle-ms", type=int, default=550, help="Wait time in ms after each action before next OCR")
    parser.add_argument("--allow-risk", action="append", default=[], help="Allow risk category: destructive, purchase, send, all")
    parser.add_argument("--print-candidates", action="store_true", help="Emit candidate list at each step")
    parser.add_argument("--dry-run", action="store_true", help="Observe once, ask Jev for 1 choice, and exit without acting")
    parser.add_argument("--model", choices=["jev", "none"], default="jev", help="Decision model ('jev' or 'none')")
    args = parser.parse_args()

    params = _parse_params(args.param)
    allowed_risks: set[str] = set()
    for r in args.allow_risk:
        for part in r.split(","):
            if part.strip():
                allowed_risks.add(part.strip().lower())

    ensure_daemon_started()

    # 1. Ensure device is unlocked
    unlock_res = send_to_daemon({"cmd": "ensure-unlocked"})
    if not unlock_res or not unlock_res.get("ok"):
        emit({"event": "error", "stage": "ensure-unlocked", "detail": unlock_res})
        return 1

    # 2. Optionally launch target app
    if args.app:
        launch_res = send_to_daemon({"cmd": "launch", "app": args.app, "kill": args.kill_app})
        emit({"event": "launch", "app": args.app, "result": launch_res})
        if not launch_res or not launch_res.get("ok"):
            return 1
        time.sleep(max(0.7, args.settle_ms / 1000.0))

    typesafe_client = None
    if args.model == "jev":
        _load_typesafe_api_key()
        from typesafe_sdk import Choice, TypeSafeClient

        typesafe_client = TypeSafeClient()

    history: list[dict[str, Any]] = []
    satisfied_params: set[str] = set()
    recent_tapped_ids: set[str] = set()
    blocked_scroll_dirs: set[str] = set()
    prev_body_texts: tuple[str, ...] = ()
    last_scroll_dir: str | None = None

    try:
        for step in range(1, args.max_steps + 1):
            t_obs = time.perf_counter()
            ocr_res = send_to_daemon({"cmd": "ocr"})
            observe_ms = round((time.perf_counter() - t_obs) * 1000, 1)
            if not ocr_res or not ocr_res.get("ok"):
                emit({"event": "error", "step": step, "stage": "ocr", "detail": ocr_res})
                return 1

            items: list[dict[str, Any]] = ocr_res.get("items", [])
            w = int(ocr_res.get("width", 1179))
            h = int(ocr_res.get("height", 2556))
            visible_texts = [it["text"] for it in items]
            body_texts = tuple(it["text"] for it in items if it["center"][1] >= 120)

            # Detect if previous scroll hit top/bottom boundary (screen body unchanged)
            if last_scroll_dir is not None and body_texts == prev_body_texts:
                blocked_scroll_dirs.add(last_scroll_dir)
            prev_body_texts = body_texts
            last_scroll_dir = None

            # Check --done-text oracle before acting
            if args.done_text and (len(satisfied_params) == len(params)):
                if any(args.done_text.lower() in t.lower() for t in visible_texts):
                    emit({
                        "event": "outcome",
                        "outcome": "verified",
                        "reason": f"done_text '{args.done_text}' found on screen",
                        "step": step - 1,
                        "visible_texts": visible_texts[:35],
                    })
                    return 0

            candidates, exec_map = _build_candidates(
                items,
                goal=args.goal,
                done_text=args.done_text or None,
                params=params,
                satisfied_params=satisfied_params,
                allowed_risks=allowed_risks,
                recent_tapped_ids=recent_tapped_ids,
                blocked_scroll_dirs=blocked_scroll_dirs,
                screen_height=h,
            )

            if args.print_candidates or args.model == "none":
                emit({
                    "event": "candidates",
                    "step": step,
                    "observe_ms": observe_ms,
                    "ocr_count": len(items),
                    "candidates": candidates,
                })
                if args.model == "none":
                    return 0

            observation = {
                "platform": "ios",
                "screen_size": [w, h],
                "step": step,
                "max_steps": args.max_steps,
                "visible_elements": [
                    {"id": it["id"], "text": it["text"], "center": it["center"]}
                    for it in items[:45]
                ],
                "parameters_status": {
                    k: ("satisfied" if k in satisfied_params else f"pending (value='{v[0]}')")
                    for k, v in params.items()
                },
                "history": history[-6:],
            }
            criteria = {c["id"]: c["description"] for c in candidates}
            instructions = (
                f"Goal: {args.goal}\n"
                + (f"Stop condition: once '{args.done_text}' is visible on screen, select 'goal_complete'.\n" if args.done_text else "")
                + "Select the single best candidate action ID for the current iOS screen state. "
                "Do not repeat an action that already succeeded in history unless necessary."
            )

            t_dec = time.perf_counter()
            resp = typesafe_client.system_one(
                state={"observation": observation},
                questions={
                    "candidate": Choice(
                        instructions=instructions,
                        criteria=criteria,
                    )
                },
            )
            decide_ms = round((time.perf_counter() - t_dec) * 1000, 1)
            ans = resp.choices["candidate"]
            selected_id = str(ans.choice)
            confidence = round(float(ans.confidence), 4) if math.isfinite(float(ans.confidence)) else 0.0

            if args.dry_run:
                emit({
                    "event": "dry_run",
                    "step": step,
                    "selected_id": selected_id,
                    "confidence": confidence,
                    "description": criteria.get(selected_id),
                    "observe_ms": observe_ms,
                    "decide_ms": decide_ms,
                })
                return 0

            spec = exec_map.get(selected_id)
            if not spec:
                emit({"event": "error", "step": step, "error": f"Unknown candidate selected: {selected_id}"})
                return 1

            if spec["action"] == "done":
                emit({
                    "event": "outcome",
                    "outcome": "completed",
                    "reason": "model selected goal_complete",
                    "step": step,
                    "confidence": confidence,
                    "observe_ms": observe_ms,
                    "decide_ms": decide_ms,
                    "visible_texts": visible_texts[:35],
                })
                return 0

            if spec["action"] == "abstain":
                emit({
                    "event": "outcome",
                    "outcome": "abstained",
                    "step": step,
                    "confidence": confidence,
                    "visible_texts": visible_texts[:35],
                })
                return 0

            t_act = time.perf_counter()
            if spec["action"] == "tap":
                act_res = send_to_daemon({"cmd": "tap", "x": spec["x"], "y": spec["y"], "hold": 0.05})
                recent_tapped_ids.add(f"{spec['text']}@{spec['y']//60}")
                blocked_scroll_dirs.clear()
                outcome_desc = f"Tapped '{spec['text']}' at ({spec['x']}, {spec['y']})"
            elif spec["action"] == "input":
                act_res = send_to_daemon({
                    "cmd": "input",
                    "text": spec["text"],
                    "x": spec["x"],
                    "y": spec["y"],
                    "clear": spec["clear"],
                    "submit": spec["submit"],
                })
                satisfied_params.add(spec["param_key"])
                blocked_scroll_dirs.clear()
                outcome_desc = f"Entered parameter '{spec['param_key']}' ('{spec['text']}') into '{spec['target_text']}'"
            elif spec["action"] == "scroll":
                act_res = send_to_daemon({
                    "cmd": "scroll",
                    "direction": spec["direction"],
                    "distance": 0.38,
                    "duration": 0.38,
                })
                last_scroll_dir = spec["direction"]
                opposite = "up" if spec["direction"] == "down" else "down"
                blocked_scroll_dirs.discard(opposite)
                outcome_desc = f"Scrolled {spec['direction']}"
            elif spec["action"] == "back":
                act_res = send_to_daemon({"cmd": "back"})
                blocked_scroll_dirs.clear()
                outcome_desc = "Swiped back from left edge"
            else:
                act_res = {"ok": False, "error": f"Unsupported action: {spec['action']}"}
                outcome_desc = "Action failed"
            act_ms = round((time.perf_counter() - t_act) * 1000, 1)

            history.append({
                "step": step,
                "selected_id": selected_id,
                "action": outcome_desc,
                "ok": bool(act_res and act_res.get("ok")),
            })

            emit({
                "event": "step",
                "step": step,
                "selected_id": selected_id,
                "confidence": confidence,
                "action": outcome_desc,
                "observe_ms": observe_ms,
                "decide_ms": decide_ms,
                "act_ms": act_ms,
            })

            if args.settle_ms > 0:
                time.sleep(args.settle_ms / 1000.0)

        # Final check after max_steps
        ocr_res = send_to_daemon({"cmd": "ocr"})
        final_texts = [it["text"] for it in (ocr_res or {}).get("items", [])]
        if args.done_text and any(args.done_text.lower() in t.lower() for t in final_texts):
            emit({
                "event": "outcome",
                "outcome": "verified",
                "reason": f"done_text '{args.done_text}' found on screen",
                "step": args.max_steps,
                "visible_texts": final_texts[:35],
            })
            return 0

        emit({
            "event": "outcome",
            "outcome": "max_steps_reached",
            "step": args.max_steps,
            "visible_texts": final_texts[:35],
        })
        return 0
    finally:
        if typesafe_client is not None:
            close_fn = getattr(typesafe_client, "close", None)
            if callable(close_fn):
                close_fn()


if __name__ == "__main__":
    sys.exit(main())
