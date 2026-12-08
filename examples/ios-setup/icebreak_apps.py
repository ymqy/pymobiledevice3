#!/usr/bin/env python3
"""
icebreak_apps.py — iOS 应用首次启动破冰 + 「设置 → App」列表权限统一巡检工具

双阶段通用流程：
  Stage 1 (cold-start): 依次冷启动目标应用，过掉首次隐私协议（含前置勾选框/下拉解锁）、
                        开屏引导与首波系统弹窗，使应用向 iOS 注册网络/通知/定位权限项。
  Stage 2 (settings-app-list): 进入「设置 → App」按应用列表逐个搜索巡检，统一修正：
                        - 无线数据       -> 无线局域网与蜂窝网络
                        - 位置           -> 使用 App 期间（修正“共享时/下次询问/永不”）
                        - 通知           -> 允许通知（开启横幅/声音/标记）
                        - 从其他App粘贴  -> 允许（免除每次粘贴口令/验证码/链接弹窗）
                        - 允许跟踪       -> 关闭

执行完毕后默认自动停止 ios_ctl 守护进程，确保真机原生软键盘正常弹出。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

IOS_DRIVER_DIR = Path(__file__).resolve().parent.parent / "ios-driver"
if str(IOS_DRIVER_DIR) not in sys.path:
    sys.path.insert(0, str(IOS_DRIVER_DIR))

from ios_ctl import ensure_daemon_started, send_to_daemon  # noqa: E402

PRESETS_PATH = Path(__file__).resolve().parent / "batch_presets.json"
BULLET_PREFIXES = ("•", "·", "○", "◯", "□", "☐", "●", "◦")

WIRELESS_DATA_ALLOW_NORM = (
    "无线局域网与蜂窝网络",
    "无线局域网与蜂窝移动网",
    "wlan与蜂窝网络",
    "wlan与蜂窝移动网",
    "wi-fi与行动数据",
    "wi-fi與行動數據",
    "wlanandcellular",
    "wi-fi&cellular",
    "wi-fiandcellular",
)

LOCATION_ALLOW_NORM = (
    "使用app时允许",
    "使用app期间允许",
    "使用app時允許",
    "使用app期間允許",
    "使用app期间",
    "使用app期間",
    "allowwhileusingapp",
)

TRACKING_DENY_NORM = (
    "要求app不跟踪",
    "要求app不追蹤",
    "askappnottotrack",
)

PASTE_ALLOW_EXACT = {
    "允许粘贴",
    "允許貼上",
    "Allow Paste",
}

SYSTEM_PROMPT_HINTS = (
    "发送通知",
    "傳送通知",
    "notifications",
    "本地网络",
    "區域網路",
    "localnetwork",
    "蓝牙",
    "藍牙",
    "bluetooth",
)

SYSTEM_ALLOW_EXACT = {"允许", "允許", "好", "Allow", "OK"}

IN_APP_PREPROMPT_HINTS = (
    "开启通知",
    "开启消息通知",
    "消息提醒",
    "动账通知",
    "开启定位",
    "位置服务",
    "开启位置",
)

IN_APP_PREPROMPT_ALLOW = (
    "立即开启",
    "去开启",
    "开启通知",
    "开启",
    "好",
    "允许",
)

AGREEMENT_CONTEXT_HINTS = (
    "隐私",
    "隱私",
    "私隱",
    "协议",
    "協議",
    "条款",
    "條款",
    "个人信息",
    "個人資料",
    "温馨提示",
    "溫馨提示",
    "尊敬的",
    "服务说明",
    "privacy",
    "terms",
    "agreement",
)

CHECKBOX_HINTS = (
    "仔细阅读",
    "阅读并接受",
    "阅读并同意",
    "閱讀並同意",
    "閱讀並接受",
    "我已阅读",
    "已阅读",
    "本人已阅读",
    "readandagree",
    "agreetothe",
)

AGREE_EXACT = (
    "同意并继续",
    "同意並繼續",
    "同意并进入",
    "同意并开启",
    "同意，开启我的手机银行之旅",
    "同意授權",
    "我已阅读并同意",
    "我同意",
    "同意",
    "接受并继续",
    "接受",
    "Agree & Continue",
    "Agree and Continue",
    "I Agree",
    "Agree",
    "Accept",
)

DISMISS_OR_ENTER_EXACT = (
    "现在体验",
    "立即体验",
    "立即體驗",
    "立即开启",
    "立即開啟",
    "开始使用",
    "開始使用",
    "进入首页",
    "進入首頁",
    "开启旅程",
    "我知道了",
    "知道了",
    "明白",
    "暂不开启",
    "暫不開啟",
    "以后再说",
    "以後再說",
    "下次再说",
    "稍后再说",
    "Get Started",
    "Got it",
    "Not Now",
    "Maybe Later",
)

LOGIN_FORM_HINTS = (
    "输入手机号",
    "輸入電話號碼",
    "请输入手机号",
    "continuewithemail",
    "enter_your_email",
    "忘记密码",
    "获取验证码",
)

FORBIDDEN_WORDS = (
    "不允许",
    "不允許",
    "不允许粘贴",
    "不允許貼上",
    "允许一次",
    "允許一次",
    "仅限无线局域网",
    "僅限",
    "不同意",
    "拒绝",
    "拒絕",
    "退出",
    "注销",
    "删除",
    "卸载",
    "don'tallow",
    "don'tallowpaste",
    "allowonce",
    "disagree",
    "decline",
)


def norm(s: str) -> str:
    return re.sub(r"\s+", "", s).strip().lower()


def _load_typesafe_key() -> None:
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


def ctl(cmd: str, **kwargs: Any) -> dict[str, Any]:
    ensure_daemon_started()
    res = send_to_daemon({"cmd": cmd, **kwargs}, timeout=25.0)
    if res is None:
        time.sleep(0.4)
        ensure_daemon_started()
        res = send_to_daemon({"cmd": cmd, **kwargs}, timeout=25.0)
    return res or {"ok": False, "error": "no daemon response"}


def refresh_hid_lease_on_home() -> None:
    """Refresh dtuhidd touch authorization lease on Home Screen before entering stealth apps."""
    ctl("home")
    time.sleep(0.25)
    ctl("stream", action="on")
    time.sleep(0.18)
    ctl("stream", action="off")
    time.sleep(0.12)


def find_norm_contains(items: list[dict[str, Any]], norm_phrases: tuple[str, ...]) -> dict[str, Any] | None:
    for p in norm_phrases:
        for it in items:
            t = norm(str(it.get("text", "")))
            if p in t:
                return it
    return None


def find_exact(items: list[dict[str, Any]], exact_list: tuple[str, ...] | set[str]) -> dict[str, Any] | None:
    if isinstance(exact_list, tuple):
        for target in exact_list:
            tn = norm(target)
            for it in items:
                if norm(str(it.get("text", ""))) == tn:
                    return it
        return None
    lookup = {norm(s) for s in exact_list}
    for it in items:
        if norm(str(it.get("text", ""))) in lookup:
            return it
    return None


def compute_checkbox_tap_coord(chk_item: dict[str, Any]) -> list[int]:
    raw_txt = str(chk_item.get("text", "")).lstrip()
    bbox = chk_item.get("bbox", [80, chk_item["center"][1], 200, 48])
    cy = int(chk_item["center"][1])
    if raw_txt.startswith(BULLET_PREFIXES):
        # Vision OCR included the checkbox/radio icon at the start of bbox
        return [int(bbox[0]) + 18, cy]
    return [max(36, int(bbox[0]) - 20), cy]


def deterministic_coldstart_step(
    items: list[dict[str, Any]],
    w: int,
    checked_agreement_box: bool,
) -> tuple[str, dict[str, Any] | None, bool]:
    all_norm = "|".join(norm(str(it.get("text", ""))) for it in items)

    # 1. iOS Wireless Data -> Wi-Fi & Cellular
    hit = find_norm_contains(items, WIRELESS_DATA_ALLOW_NORM)
    if hit:
        return ("wireless_data_allow", hit, checked_agreement_box)

    # 2. iOS Location -> Allow While Using App (never Allow Once!)
    hit = find_norm_contains(items, LOCATION_ALLOW_NORM)
    if hit:
        return ("location_while_using", hit, checked_agreement_box)

    # 3. iOS App Tracking Transparency -> Ask App Not to Track
    hit = find_norm_contains(items, TRACKING_DENY_NORM)
    if hit:
        return ("att_do_not_track", hit, checked_agreement_box)

    # 4. iOS Pasteboard -> Exact match '允许粘贴' (never substring-matching '不允许粘贴'!)
    hit = find_exact(items, PASTE_ALLOW_EXACT)
    if hit:
        return ("paste_allow", hit, checked_agreement_box)

    # 5. iOS Notifications / Local Network / Bluetooth -> Allow / OK
    if any(h in all_norm for h in SYSTEM_PROMPT_HINTS):
        allow_it = find_exact(items, SYSTEM_ALLOW_EXACT)
        if allow_it:
            return ("system_permission_allow", allow_it, checked_agreement_box)

    # 6. In-App Notification / Location Pre-Prompt -> Tap positive open/enable button
    if any(norm(h) in all_norm for h in IN_APP_PREPROMPT_HINTS):
        pre_btn = find_exact(items, IN_APP_PREPROMPT_ALLOW)
        if pre_btn:
            return ("in_app_preprompt_allow", pre_btn, checked_agreement_box)

    # 7. Splash Ad Skip (must be in right-side corner, never on a login form)
    is_login_form = any(h in all_norm for h in LOGIN_FORM_HINTS)
    if not is_login_form:
        for it in items:
            txt = str(it.get("text", "")).strip()
            cx = it["center"][0]
            if (
                cx > w * 0.64
                and 2 <= len(txt) <= 8
                and (txt.startswith("跳过") or txt.startswith("跳過") or txt.lower().startswith("skip"))
            ):
                return ("skip_splash", it, checked_agreement_box)

    # 8. Privacy / Terms Agreement Modal (proactively check checkbox first if present!)
    if any(norm(h) in all_norm for h in AGREEMENT_CONTEXT_HINTS):
        agree_btn = find_exact(items, AGREE_EXACT)
        if agree_btn:
            chk = find_norm_contains(items, CHECKBOX_HINTS)
            if chk and not checked_agreement_box:
                coord = compute_checkbox_tap_coord(chk)
                return ("check_agreement_box", {"center": coord, "text": "<checkbox>"}, True)
            return ("privacy_agree", agree_btn, checked_agreement_box)

    # 9. Onboarding Enter / Dismiss Button
    enter_btn = find_exact(items, DISMISS_OR_ENTER_EXACT)
    if enter_btn:
        return ("onboarding_enter", enter_btn, checked_agreement_box)

    return ("none", None, checked_agreement_box)


def coldstart_single_app(
    bundle_id: str,
    name: str,
    typesafe_client: Any = None,
    max_rounds: int = 9,
) -> list[str]:
    actions: list[str] = []
    ctl("ensure-unlocked")
    launch_res = ctl("launch", app=bundle_id, kill=False)
    if not launch_res.get("ok"):
        return [f"launch_failed({launch_res.get('error')})"]

    time.sleep(1.8)
    checked_box = False
    prev_sig = ""
    stagnant_count = 0
    post_agree_settled = False

    for step in range(1, max_rounds + 1):
        ocr_res = ctl("ocr")
        if not ocr_res.get("ok"):
            time.sleep(0.8)
            continue

        items: list[dict[str, Any]] = ocr_res.get("items", [])
        w = int(ocr_res.get("width", 1179))
        cur_sig = "|".join(str(it.get("text", "")).strip() for it in items if it["center"][1] > 120)

        # Wait if still on cold-start splash screen with <= 5 body labels
        body_items = [it for it in items if it["center"][1] > 120]
        if len(body_items) <= 5 and step <= 4:
            time.sleep(1.4)
            continue

        if prev_sig and cur_sig == prev_sig:
            stagnant_count += 1
        else:
            stagnant_count = 0
        prev_sig = cur_sig

        # Recovery if previous tap didn't change screen (e.g. privacy scroll required or HID lease stale)
        if stagnant_count >= 2:
            if any(norm(h) in norm(cur_sig) for h in AGREEMENT_CONTEXT_HINTS):
                ctl("scroll", direction="down", distance=0.45)
                actions.append("scroll_privacy_modal")
                stagnant_count = 0
                time.sleep(0.8)
                continue
            break

        reason, target, checked_box = deterministic_coldstart_step(items, w, checked_box)
        if target is not None:
            tx, ty = target["center"]
            ctl("tap", x=tx, y=ty)
            actions.append(f"{reason}({target.get('text', '')})")
            if reason == "check_agreement_box":
                time.sleep(0.45)
            elif reason == "privacy_agree":
                post_agree_settled = False
                time.sleep(2.0)
            else:
                time.sleep(1.25)
            continue

        # Give Wave-3 delayed post-agreement Location/Notification prompts 2.2s to appear before exiting
        if not post_agree_settled:
            post_agree_settled = True
            time.sleep(2.2)
            continue

        break

    return actions


def open_settings_app_list() -> bool:
    """Navigate Settings to '设置 → App' list view."""
    ctl("launch", app="com.apple.Preferences", kill=True)
    time.sleep(1.2)
    for _ in range(6):
        r = ctl("ocr")
        items = r.get("items", [])
        # Already inside App list?
        if any(str(it.get("text", "")).strip() == "搜索App" for it in items):
            return True
        app_row = next(
            (it for it in items if str(it.get("text", "")).strip() == "App" and it["center"][1] > 350),
            None,
        )
        if app_row:
            ctl("tap", x=app_row["center"][0], y=app_row["center"][1])
            time.sleep(1.0)
            return True
        ctl("scroll", direction="down", distance=0.6)
        time.sleep(0.4)
    return False


def enforce_permissions_in_settings_app_list(app_names: list[str]) -> list[dict[str, Any]]:
    """
    Iterate through target apps inside '设置 → App' (App 列表) via '搜索App',
    uniformly enforcing:
      - 无线数据 -> 无线局域网与蜂窝网络
      - 位置 (if present) -> 使用App期间
      - 通知 (if present) -> 允许通知 ON
    """
    report: list[dict[str, Any]] = []
    if not open_settings_app_list():
        return [{"error": "无法进入 设置 → App 列表"}]

    for idx, app_name in enumerate(app_names, 1):
        if idx % 6 == 0:
            # Keep HID lease fresh periodically without touching sensitive apps
            ctl("stream", action="on")
            time.sleep(0.15)
            ctl("stream", action="off")

        changes: list[str] = []
        r_list = ctl("ocr")
        list_items = r_list.get("items", [])
        search_bar = next(
            (it for it in list_items if it["center"][1] > 2200 and ("搜索" in it["text"] or "Q" in it["text"] or it["center"][0] < 500)),
            {"center": [300, 2402]},
        )

        # Search app name in bottom '搜索App' field (never submit Enter)
        ctl("input", text=app_name, x=search_bar["center"][0], y=2402, clear=True, submit=False)
        time.sleep(0.75)

        r_search = ctl("ocr")
        s_items = r_search.get("items", [])
        key_prefix = norm(app_name)[:3]
        matched_row = next(
            (
                it
                for it in s_items
                if 260 < it["center"][1] < 1600 and (norm(app_name) in norm(it["text"]) or key_prefix in norm(it["text"]))
            ),
            None,
        )
        if not matched_row:
            report.append({"name": app_name, "found": False, "changes": []})
            continue

        ctl("tap", x=matched_row["center"][0], y=matched_row["center"][1])
        time.sleep(0.8)

        # Inspect App permission rows inside Settings -> App -> <App>
        for _ in range(4):
            r_detail = ctl("ocr")
            d_items = r_detail.get("items", [])
            acted_in_detail = False

            # 1. Check 位置 (Location) -> Ensure '使用期间'
            loc_label = next((it for it in d_items if str(it["text"]).strip() == "位置" and it["center"][0] < 500), None)
            if loc_label:
                ly = loc_label["center"][1]
                loc_val = next(
                    (it for it in d_items if abs(it["center"][1] - ly) < 45 and it["center"][0] > 600),
                    None,
                )
                val_txt = norm(loc_val["text"]) if loc_val else ""
                if "使用期间" not in val_txt and "始终" not in val_txt:
                    ctl("tap", x=loc_label["center"][0], y=ly)
                    time.sleep(0.65)
                    r_loc = ctl("ocr")
                    opt = find_norm_contains(r_loc.get("items", []), ("使用app期间", "使用app期間", "使用期间"))
                    if opt:
                        ctl("tap", x=opt["center"][0], y=opt["center"][1])
                        changes.append("位置->使用App期间")
                        time.sleep(0.4)
                    ctl("back")
                    time.sleep(0.65)
                    acted_in_detail = True
                    continue

            # 2. Check 通知 (Notifications) -> Ensure enabled (when enabled, subtitle '横幅/声音/标记' sits ~70px below; when disabled, right side says '关闭')
            notif_label = next((it for it in d_items if str(it["text"]).strip() == "通知" and it["center"][0] < 500), None)
            if notif_label:
                ny = notif_label["center"][1]
                notif_off = any(
                    abs(it["center"][1] - ny) < 45 and it["center"][0] > 650 and ("关闭" in it["text"] or "關閉" in it["text"])
                    for it in d_items
                )
                has_banner_sub = any(
                    0 < (it["center"][1] - ny) < 95 and any(k in it["text"] for k in ("横幅", "声音", "标记", "提醒"))
                    for it in d_items
                )
                if notif_off or not has_banner_sub:
                    ctl("tap", x=notif_label["center"][0], y=ny)
                    time.sleep(0.65)
                    r_nf = ctl("ocr")
                    nf_items = r_nf.get("items", [])
                    # If only '允许通知' is visible without '锁屏 / 横幅', switch is currently OFF -> tap switch at right edge
                    has_styles = any(any(k in it["text"] for k in ("锁屏", "通知中心", "横幅")) for it in nf_items)
                    allow_row = next((it for it in nf_items if "允许通知" in norm(it["text"])), None)
                    if allow_row and not has_styles:
                        ctl("tap", x=1015, y=allow_row["center"][1])
                        changes.append("通知->允许通知")
                        time.sleep(0.5)
                    ctl("back")
                    time.sleep(0.65)
                    acted_in_detail = True
                    continue

            # 3. Check 无线数据 (Wireless Data) -> Ensure '无线局域网与蜂窝网络'
            wd_label = next((it for it in d_items if str(it["text"]).strip() == "无线数据" and it["center"][0] < 500), None)
            if wd_label:
                wy = wd_label["center"][1]
                wd_val = next(
                    (it for it in d_items if abs(it["center"][1] - wy) < 45 and it["center"][0] > 550),
                    None,
                )
                w_txt = norm(wd_val["text"]) if wd_val else ""
                if "蜂窝" not in w_txt and "行動" not in w_txt:
                    ctl("tap", x=wd_label["center"][0], y=wy)
                    time.sleep(0.65)
                    r_wd = ctl("ocr")
                    opt_wd = find_norm_contains(r_wd.get("items", []), WIRELESS_DATA_ALLOW_NORM)
                    if opt_wd:
                        ctl("tap", x=opt_wd["center"][0], y=opt_wd["center"][1])
                        changes.append("无线数据->无线局域网与蜂窝网络")
                        time.sleep(0.4)
                    ctl("back")
                    time.sleep(0.65)
                    acted_in_detail = True
                    continue

            # 4. Check 从其他App粘贴 (Paste from Other Apps, if present) -> Ensure '允许' (instead of '询问' / '拒绝')
            paste_label = next(
                (
                    it
                    for it in d_items
                    if it["center"][0] < 600
                    and (
                        ("其他" in it["text"] and ("粘贴" in it["text"] or "貼上" in it["text"]))
                        or "pastefromotherapps" in norm(it["text"])
                    )
                ),
                None,
            )
            if paste_label:
                py = paste_label["center"][1]
                paste_val = next(
                    (it for it in d_items if abs(it["center"][1] - py) < 45 and it["center"][0] > 650),
                    None,
                )
                p_txt = norm(paste_val["text"]) if paste_val else ""
                if not any(k in p_txt for k in ("允许", "允許", "allow")):
                    ctl("tap", x=paste_label["center"][0], y=py)
                    time.sleep(0.65)
                    r_ps = ctl("ocr")
                    opt_ps = next(
                        (
                            it
                            for it in r_ps.get("items", [])
                            if it["center"][1] > 350 and norm(it["text"]) in {"允许", "允許", "allow"}
                        ),
                        None,
                    )
                    if opt_ps:
                        ctl("tap", x=opt_ps["center"][0], y=opt_ps["center"][1])
                        changes.append("从其他App粘贴->允许")
                        time.sleep(0.4)
                    ctl("back")
                    time.sleep(0.65)
                    acted_in_detail = True
                    continue

            if not acted_in_detail:
                break

        report.append({"name": app_name, "found": True, "changes": changes})
        ctl("back")
        time.sleep(0.65)

    return report


def resolve_app_list(source: str, explicit_apps: list[str]) -> list[tuple[str, str]]:
    """Load target (bundle_id, app_name) pairs dynamically from installed device apps or preset."""
    with urllib.request.urlopen("http://localhost:18090/api/device/status", timeout=10) as r:
        status_data = json.loads(r.read().decode("utf-8"))
    installed_map: dict[str, dict[str, Any]] = status_data.get("installedApps", {})

    if explicit_apps:
        out: list[tuple[str, str]] = []
        for q in explicit_apps:
            if q in installed_map:
                out.append((q, installed_map[q].get("name") or q))
                continue
            for bid, info in installed_map.items():
                if norm(q) in norm(info.get("name", "")) or norm(q) == norm(bid):
                    out.append((bid, info.get("name") or bid))
                    break
        return out

    if source == "preset" and PRESETS_PATH.exists():
        presets = json.loads(PRESETS_PATH.read_text(encoding="utf-8"))
        preset = next((p for p in presets if p.get("id") == "ios-bank-proxy"), presets[0])
        return [
            (bid, installed_map[bid].get("name") or bid)
            for bid in preset.get("selectedBundleIds", [])
            if bid != "com.nssurge.inc.surge-ios" and bid in installed_map
        ]

    # Default 'installed': all installed user apps on iPhone (sorted cleanly by name, excluding active Surge tunnel)
    return sorted(
        [
            (bid, info.get("name") or bid)
            for bid, info in installed_map.items()
            if bid != "com.nssurge.inc.surge-ios"
        ],
        key=lambda pair: pair[1],
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="iOS 新装应用通用破冰 + 「设置 → App」列表权限统一巡检工具"
    )
    parser.add_argument(
        "--source",
        choices=["installed", "preset"],
        default="installed",
        help="App 列表来源：installed=真机全部已安装用户 App 列表（默认），preset=当前勾选预设清单",
    )
    parser.add_argument(
        "--mode",
        choices=["settings-only", "coldstart-and-settings", "coldstart-only"],
        default="settings-only",
        help="执行模式：settings-only=直接在「设置 → App」按列表核验修正权限（默认）；coldstart-and-settings=先逐个冷启动过协议再进设置列表兜底",
    )
    parser.add_argument("--app", action="append", default=[], help="仅处理指定应用名或 Bundle ID（可多次传入）")
    parser.add_argument("--keep-daemon", action="store_true", help="完成后保留 ios_ctl 守护进程不退出")
    args = parser.parse_args()

    _load_typesafe_key()
    targets = resolve_app_list(args.source, args.app)
    print(f"📋 目标 App 列表共 {len(targets)} 款（模式: {args.mode}）", flush=True)

    try:
        refresh_hid_lease_on_home()

        if args.mode in ("coldstart-and-settings", "coldstart-only"):
            for idx, (bid, name) in enumerate(targets, 1):
                if idx % 5 == 0:
                    refresh_hid_lease_on_home()
                acts = coldstart_single_app(bid, name)
                summary = " -> ".join(acts) if acts else "已就绪"
                print(f"[冷启动 {idx}/{len(targets)}] {name} ({bid}): {summary}", flush=True)

        if args.mode in ("settings-only", "coldstart-and-settings"):
            names = [name for _, name in targets]
            rep = enforce_permissions_in_settings_app_list(names)
            for idx, item in enumerate(rep, 1):
                if not item.get("found"):
                    print(f"[设置列表 {idx}/{len(rep)}] ⚠️ 未匹配到: {item.get('name')}", flush=True)
                else:
                    ch = "，".join(item["changes"]) if item["changes"] else "权限均已就绪"
                    print(f"[设置列表 {idx}/{len(rep)}] ✅ {item['name']}: {ch}", flush=True)

        ctl("home")
    finally:
        if not args.keep_daemon:
            subprocess.run(
                [str(IOS_DRIVER_DIR / "ios_ctl.py"), "stop"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            print("🔓 已退出 ios_ctl 守护进程，真机原生软键盘保持正常可用。", flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
