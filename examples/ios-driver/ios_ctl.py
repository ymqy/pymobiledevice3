#!/usr/bin/env python3
"""
ios_ctl.py — 毫秒级 iOS 17.4+ 无线自动化控制引擎 (基于 CoreDeviceProxy + Universal HID + DVT)

架构说明：
- 采用「后台常驻守护进程 (Daemon) + 极速 Unix Socket 客户端」架构。
- 首次调用任意命令时，自动在后台拉起守护进程并保持：
  1. UserspaceRsdTunnel (免 Root CoreDeviceProxy 无线隧道)
  2. touch_session (UniversalHIDService + DisplayService 媒体流鉴权门禁长连接)
  3. DvtProvider + Screenshot (DVT 极速截屏通道长连接)
- 从而将单次截屏耗时从 ~5000ms 降至 ~180ms，单次点击耗时从 ~3000ms 降至 ~55ms。
"""

import argparse
import asyncio
import contextlib
import io
import json
import os
import signal
import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any, Optional

SOCK_PATH = "/tmp/ios_ctl.sock"
PID_PATH = "/tmp/ios_ctl.pid"
LOG_PATH = "/tmp/ios_ctl.log"
WEB_PORT = int(os.environ.get("IOS_WEB_PORT", "18080"))
WEB_URL = f"http://127.0.0.1:{WEB_PORT}"
CONFIG_PATH = Path.home() / ".config" / "ios-driver" / "config.json"

DEFAULT_STEALTH_APPS: list[str] = [
    "招商银行",
    "工商银行",
    "建设银行",
    "农业银行",
    "中国银行",
    "交通银行",
    "云闪付",
    "丰收互联",
    "平安口袋银行",
    "中信银行",
    "民生银行",
    "浦发银行",
    "兴业银行",
    "cmb",
    "icbc",
    "ccb",
    "abchina",
    "boc",
    "unionpay",
]


def load_config() -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "passcode": "",
        "auto_stealth_on_sensitive_app": True,
        "stealth_apps": list(DEFAULT_STEALTH_APPS),
    }
    if CONFIG_PATH.exists():
        with contextlib.suppress(Exception):
            loaded = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg.update(loaded)
    if not isinstance(cfg.get("stealth_apps"), list):
        cfg["stealth_apps"] = list(DEFAULT_STEALTH_APPS)
    return cfg


def save_config(cfg: dict[str, Any]) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    with contextlib.suppress(Exception):
        CONFIG_PATH.chmod(0o600)


def _run_vision_ocr_sync(
    png_bytes: bytes,
    save_som_path: Optional[str] = None,
) -> tuple[int, int, list[dict[str, Any]]]:
    """Run macOS native Vision.framework VNRecognizeTextRequest on PNG bytes in-memory."""
    import Vision
    from PIL import Image, ImageDraw

    im = Image.open(io.BytesIO(png_bytes))
    w, h = im.size

    req = Vision.VNRecognizeTextRequest.alloc().init()
    req.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
    req.setRecognitionLanguages_(["zh-Hans", "zh-Hant", "en-US"])
    req.setUsesLanguageCorrection_(True)

    handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(png_bytes, None)
    handler.performRequests_error_([req], None)

    raw_items: list[dict[str, Any]] = []
    for obs in req.results() or []:
        cand = obs.topCandidates_(1)
        if not cand:
            continue
        text = str(cand[0].string()).strip()
        if not text:
            continue
        conf = float(cand[0].confidence())
        bb = obs.boundingBox()
        bx = bb.origin.x * w
        by = (1.0 - bb.origin.y - bb.size.height) * h
        bw = bb.size.width * w
        bh = bb.size.height * h
        cx = bx + bw / 2.0
        cy = by + bh / 2.0
        raw_items.append({
            "text": text,
            "confidence": round(conf, 3),
            "center": [round(cx), round(cy)],
            "bbox": [round(bx), round(by), round(bw), round(bh)],
        })

    # Sort top-to-bottom (grouped in 28px rows), then left-to-right
    raw_items.sort(key=lambda it: (it["center"][1] // 28, it["center"][0]))
    for idx, item in enumerate(raw_items, 1):
        item["id"] = idx

    if save_som_path:
        out_p = Path(save_som_path).expanduser().resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        rgb = im.convert("RGB")
        draw = ImageDraw.Draw(rgb)
        for item in raw_items:
            bx, by, bw, bh = item["bbox"]
            draw.rectangle([bx, by, bx + bw, by + bh], outline=(255, 59, 48), width=3)
            tag = f"#{item['id']}"
            ty = max(0, by - 22)
            draw.rectangle([bx, ty, bx + max(36, len(tag) * 11), ty + 22], fill=(255, 59, 48))
            draw.text((bx + 4, ty + 3), tag, fill=(255, 255, 255))
        if out_p.suffix.lower() in (".jpg", ".jpeg"):
            rgb.save(out_p, format="JPEG", quality=85, optimize=True)
        else:
            rgb.save(out_p, format="PNG")

    return w, h, raw_items


def _match_ocr_items(
    items: list[dict[str, Any]],
    query: str,
    exact: bool = False,
) -> list[dict[str, Any]]:
    import re

    q = query.strip().lower()
    if not q:
        return []
    if exact:
        return [it for it in items if it["text"].strip().lower() == q]

    tier0 = [it for it in items if it["text"].strip().lower() == q]
    tier1 = [it for it in items if q in it["text"].strip().lower() and it not in tier0]
    norm_q = re.sub(r"[\s\W_]+", "", q)
    tier2 = []
    if norm_q:
        for it in items:
            if it in tier0 or it in tier1:
                continue
            norm_t = re.sub(r"[\s\W_]+", "", it["text"].strip().lower())
            if norm_q and norm_q in norm_t:
                tier2.append(it)
    return tier0 + tier1 + tier2

# 常用 App 别名映射（若传入名称不在表中，还会自动模糊匹配手机已安装 App 的中文/英文名）
APP_ALIASES: dict[str, str] = {
    "settings": "com.apple.Preferences",
    "设置": "com.apple.Preferences",
    "系统设置": "com.apple.Preferences",
    "safari": "com.apple.mobilesafari",
    "浏览器": "com.apple.mobilesafari",
    "appstore": "com.apple.AppStore",
    "camera": "com.apple.camera",
    "相机": "com.apple.camera",
    "photos": "com.apple.mobileslideshow",
    "相册": "com.apple.mobileslideshow",
    "照片": "com.apple.mobileslideshow",
    "messages": "com.apple.MobileSMS",
    "短信": "com.apple.MobileSMS",
    "信息": "com.apple.MobileSMS",
    "phone": "com.apple.mobilephone",
    "电话": "com.apple.mobilephone",
    "notes": "com.apple.mobilenotes",
    "备忘录": "com.apple.mobilenotes",
    "calendar": "com.apple.mobilecal",
    "日历": "com.apple.mobilecal",
    "clock": "com.apple.mobiletimer",
    "时钟": "com.apple.mobiletimer",
    "files": "com.apple.DocumentsApp",
    "文件": "com.apple.DocumentsApp",
    "wechat": "com.tencent.xin",
    "微信": "com.tencent.xin",
    "qq": "com.tencent.mqq",
    "xiaohongshu": "com.xingin.discover",
    "小红书": "com.xingin.discover",
    "douyin": "com.ss.iphone.ugc.Aweme",
    "抖音": "com.ss.iphone.ugc.Aweme",
    "alipay": "com.alipay.iphoneclient",
    "支付宝": "com.alipay.iphoneclient",
    "taobao": "com.taobao.taobao4iphone",
    "淘宝": "com.taobao.taobao4iphone",
    "jd": "com.360buy.jdmobile",
    "京东": "com.360buy.jdmobile",
    "pinduoduo": "com.xunmeng.pinduoduo",
    "拼多多": "com.xunmeng.pinduoduo",
    "meituan": "com.meituan.imeituan",
    "美团": "com.meituan.imeituan",
    "eleme": "me.ele.ios.eleme",
    "饿了么": "me.ele.ios.eleme",
    "bilibili": "tv.danmaku.bilianime",
    "b站": "tv.danmaku.bilianime",
    "哔哩哔哩": "tv.danmaku.bilianime",
    "feishu": "com.bytedance.ee.lark",
    "飞书": "com.bytedance.ee.lark",
    "dingtalk": "com.laiwang.DingTalk",
    "钉钉": "com.laiwang.DingTalk",
    "x": "com.atebits.Tweetie2",
    "twitter": "com.atebits.Tweetie2",
    "telegram": "ph.telegra.Telegraph",
    "youtube": "com.google.ios.youtube",
}


class IOSDaemon:
    def __init__(self, udid: Optional[str] = None) -> None:
        self.udid = udid
        self.stack: Optional[contextlib.AsyncExitStack] = None
        self.rsd: Any = None
        self.web_server: Any = None
        self.web_task: Optional[asyncio.Task[None]] = None
        self.dvt: Any = None
        self.shot: Any = None
        self.lock = asyncio.Lock()
        # 默认 iPhone 15 Pro 截图分辨率，首次截图后自动更新为真实分辨率
        self.screen_width: int = 1179
        self.screen_height: int = 2556
        self.last_img_width: int = 1179
        self.last_img_height: int = 2556
        self.last_ocr_items: list[dict[str, Any]] = []
        self.app_cache: dict[str, str] = {}
        self.is_locked: bool = False
        self.is_screen_blanked: bool = False
        self.locked_since: Optional[float] = None
        self.last_unlocked_at: float = time.time()
        self.notify_task: Optional[asyncio.Task[None]] = None

    @property
    def hid(self) -> Any:
        return self.web_server._uhs if self.web_server else None

    async def ensure_connected(self) -> None:
        if (
            self.rsd is not None
            and self.web_server is not None
            and self.web_task is not None
            and not self.web_task.done()
            and self.shot is not None
        ):
            await self.web_server._ensure_hid()
            return
        await self.close_session()
        import platform

        from pymobiledevice3.remote.core_device.screen_stream import ScreenStreamServer
        from pymobiledevice3.services.dvt.instruments.dvt_provider import DvtProvider
        from pymobiledevice3.services.dvt.instruments.screenshot import Screenshot

        stack = contextlib.AsyncExitStack()
        try:
            if platform.system() == "Darwin":
                from pymobiledevice3.remote import native_tunnel

                # 使用 NativeRemotedTunnel 独立上下文，避免 establish_native_rsd 内部全局单例缓存旧失效隧道
                tunnel = native_tunnel.NativeRemotedTunnel(serial=self.udid)
                rsd = await stack.enter_async_context(tunnel)
            else:
                from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel

                rsd = await stack.enter_async_context(UserspaceRsdTunnel(serial=self.udid, autopair=True))

            # 仅在手机黑屏息屏状态下发送一次 Home 键唤醒屏幕，避免亮屏时误退前台应用
            from pymobiledevice3.remote.core_device.hid_service import (
                HID_BUTTON_STATE_DOWN,
                HID_BUTTON_STATE_UP,
                IndigoHIDService,
            )
            from pymobiledevice3.services.notification_proxy import RemoteNotificationProxyService

            with contextlib.suppress(Exception):
                async with RemoteNotificationProxyService(rsd) as np_query:
                    blank_st = await np_query.notify_get_state("com.apple.springboard.hasBlankedScreen")
                if blank_st:
                    async with IndigoHIDService(rsd) as indigo:
                        await indigo.send_button(0x0C, 0x40, HID_BUTTON_STATE_DOWN)
                        await asyncio.sleep(0.05)
                        await indigo.send_button(0x0C, 0x40, HID_BUTTON_STATE_UP)
                        await asyncio.sleep(0.15)

            dvt = await stack.enter_async_context(DvtProvider(rsd))
            shot = await stack.enter_async_context(Screenshot(dvt))

            web_server = ScreenStreamServer(
                rsd,
                bind="127.0.0.1",
                http_port=WEB_PORT,
                audio_default_on=False,
                motion_idr=False,
            )
            web_server._dvt_screenshot = shot
            web_task = asyncio.create_task(web_server.serve())
            # 等待视频流预热完成（同时自动打开 dtuhidd 触控鉴权门禁并保持屏幕常亮）
            for _ in range(120):
                if web_task.done():
                    exc = web_task.exception()
                    if exc:
                        raise exc
                    break
                if web_server._active_service is not None and web_server._saw_first_key:
                    break
                await asyncio.sleep(0.05)
            await web_server._ensure_hid()

            self.stack = stack
            self.rsd = rsd
            self.web_server = web_server
            self.web_task = web_task
            self.dvt = dvt
            self.shot = shot
        except Exception:
            await stack.aclose()
            raise

    async def close_session(self) -> None:
        if self.web_task is not None and not self.web_task.done():
            self.web_task.cancel()
            with contextlib.suppress(BaseException):
                await self.web_task
        if self.stack is not None:
            with contextlib.suppress(Exception):
                await self.stack.aclose()
        # 清理 pymobiledevice3 可能残留的全局 CLI 隧道单例
        with contextlib.suppress(Exception):
            from pymobiledevice3.remote import native_tunnel
            if getattr(native_tunnel, "_cli_native_tunnel", None) is not None:
                await native_tunnel._cli_native_tunnel.aclose()
                native_tunnel._cli_native_tunnel = None
        self.stack = None
        self.rsd = None
        self.web_server = None
        self.web_task = None
        self.dvt = None
        self.shot = None

    def _to_hid_coords(self, x: float, y: float) -> tuple[int, int]:
        """将像素坐标 (相对于最近一次截图宽高) 或归一化坐标 (0..1) 转换为 0..65535 HID 坐标"""
        if 0.0 <= x <= 1.0 and 0.0 <= y <= 1.0 and (isinstance(x, float) or isinstance(y, float)):
            hx = round(x * 65535)
            hy = round(y * 65535)
        else:
            hx = round(x * 65535 / max(self.last_img_width, 1))
            hy = round(y * 65535 / max(self.last_img_height, 1))
        return max(0, min(65535, hx)), max(0, min(65535, hy))

    async def handle_request(self, req: dict[str, Any]) -> dict[str, Any]:
        from pymobiledevice3.exceptions import (
            ConnectionFailedError,
            ConnectionTerminatedError,
            InvalidConnectionError,
            PyMobileDevice3Exception,
        )

        async with self.lock:
            t0 = time.perf_counter()
            for attempt in range(2):
                try:
                    await self.ensure_connected()
                    res = await self._dispatch(req)
                    res["elapsed_ms"] = round((time.perf_counter() - t0) * 1000)
                    return res
                except (
                    OSError,
                    EOFError,
                    ConnectionError,
                    asyncio.TimeoutError,
                    ConnectionTerminatedError,
                    ConnectionFailedError,
                    InvalidConnectionError,
                ) as e:
                    await self.close_session()
                    if attempt == 1:
                        return {
                            "ok": False,
                            "error": f"{type(e).__name__}: {e}",
                            "elapsed_ms": round((time.perf_counter() - t0) * 1000),
                        }
                except Exception as e:
                    # 如果内部协议/底层通道因断连中断，也尝试重连一次
                    err_str = str(e).lower()
                    if attempt == 0 and any(k in err_str for k in ("connection", "terminated", "broken", "closed", "reset", "route to host")):
                        await self.close_session()
                        continue
                    return {
                        "ok": False,
                        "error": f"{type(e).__name__}: {e}",
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000),
                    }
            return {"ok": False, "error": "Unreachable"}

    async def _dispatch(self, req: dict[str, Any]) -> dict[str, Any]:
        cmd = req.get("cmd")
        from pymobiledevice3.remote.core_device.app_service import AppServiceService
        from pymobiledevice3.remote.core_device.hid_service import (
            ASCII_TO_HID,
            DIGITIZER_SURFACE_MAIN_TOUCHSCREEN,
            HID_BUTTON_STATE_DOWN,
            HID_BUTTON_STATE_UP,
            KEY_BACKSPACE,
            KEY_DOWN,
            KEY_ENTER,
            KEY_ESC,
            KEY_LEFT,
            KEY_LEFT_SHIFT,
            KEY_RIGHT,
            KEY_TAB,
            KEY_UP,
            TOUCHSCREEN_STATE_CONTACT,
            TOUCHSCREEN_STATE_RELEASE,
            IndigoHIDService,
        )
        from pymobiledevice3.remote.core_device.pasteboard_service import (
            GENERAL_PASTEBOARD,
            PasteboardService,
            snapshot_text,
            text_item,
        )

        if (
            cmd
            in (
                "tap",
                "tap-text",
                "tap-id",
                "swipe",
                "scroll",
                "back",
                "key",
                "hotkey",
                "clear-text",
                "type",
                "input",
                "home",
                "lock",
                "wake",
                "unlock",
                "ensure-unlocked",
            )
            and self.web_server is not None
        ):
            self.web_server._last_input_t = asyncio.get_running_loop().time()

        if cmd in ("status", "web", "mirror"):
            ws = self.web_server
            is_locked = bool(ws._is_locked) if ws else False
            is_blanked = bool(ws._is_screen_blanked) if ws else False
            locked_since = ws._locked_since if ws else None
            locked_sec = round(time.time() - locked_since) if (is_locked and locked_since) else 0
            hours_left = round(max(0.0, (72 * 3600 - locked_sec) / 3600.0), 2)
            cfg = load_config()
            return {
                "ok": True,
                "udid": self.rsd.udid,
                "product_version": getattr(self.rsd, "product_version", None),
                "web_url": WEB_URL,
                "stream_enabled": not bool(ws._stealth_mode) if ws else True,
                "stealth_mode": bool(ws._stealth_mode) if ws else False,
                "locked": is_locked,
                "screen_on": not is_blanked,
                "locked_seconds": locked_sec,
                "hours_until_72h_reboot": hours_left,
                "has_saved_passcode": bool(cfg.get("passcode") or os.environ.get("IOS_PASSCODE")),
                "screen_size": [self.screen_width, self.screen_height],
                "last_screenshot_size": [self.last_img_width, self.last_img_height],
            }

        elif cmd == "config":
            cfg = load_config()
            changed = False
            if req.get("set_passcode") is not None:
                cfg["passcode"] = str(req["set_passcode"]).strip()
                changed = True
            if req.get("add_stealth_app"):
                app_kw = str(req["add_stealth_app"]).strip()
                if app_kw and app_kw not in cfg["stealth_apps"]:
                    cfg["stealth_apps"].append(app_kw)
                    changed = True
            if req.get("remove_stealth_app"):
                app_kw = str(req["remove_stealth_app"]).strip()
                if app_kw in cfg["stealth_apps"]:
                    cfg["stealth_apps"].remove(app_kw)
                    changed = True
            if req.get("auto_stealth") in ("on", "off"):
                cfg["auto_stealth_on_sensitive_app"] = req["auto_stealth"] == "on"
                changed = True
            if changed:
                save_config(cfg)
            masked = dict(cfg)
            if masked.get("passcode"):
                masked["passcode"] = "*" * len(str(masked["passcode"]))
            return {"ok": True, "config_path": str(CONFIG_PATH), "config": masked}

        elif cmd == "stream":
            action = str(req.get("action") or "status").lower()
            ws = self.web_server
            if action == "off":
                return await ws.set_stealth_mode(True)
            elif action == "on":
                return await ws.set_stealth_mode(False)
            elif action == "toggle":
                return await ws.set_stealth_mode(not ws._stealth_mode)
            else:
                return {
                    "ok": True,
                    "stealth_mode": bool(ws._stealth_mode),
                    "stream_enabled": not bool(ws._stealth_mode),
                }

        elif cmd == "screenshot":
            from PIL import Image

            out_path = Path(req.get("path") or "/tmp/ios_screen.png").expanduser().resolve()
            scale = float(req.get("scale") or 1.0)
            async with self.web_server._dvt_lock:
                png_bytes = await self.shot.get_screenshot()
            im = Image.open(io.BytesIO(png_bytes))
            self.screen_width, self.screen_height = im.size
            if scale != 1.0 and 0.1 <= scale <= 2.0:
                new_w = max(1, round(im.width * scale))
                new_h = max(1, round(im.height * scale))
                im = im.resize((new_w, new_h), Image.Resampling.LANCZOS)
            self.last_img_width, self.last_img_height = im.size
            out_path.parent.mkdir(parents=True, exist_ok=True)
            if out_path.suffix.lower() in (".jpg", ".jpeg"):
                im.convert("RGB").save(out_path, format="JPEG", quality=82, optimize=True)
            else:
                im.save(out_path, format="PNG")
            return {
                "ok": True,
                "path": str(out_path),
                "width": self.last_img_width,
                "height": self.last_img_height,
                "native_width": self.screen_width,
                "native_height": self.screen_height,
                "size_kb": round(out_path.stat().st_size / 1024, 1),
            }

        elif cmd == "ocr":
            async with self.web_server._dvt_lock:
                png_bytes = await self.shot.get_screenshot()
            som_path = req.get("save_som")
            w, h, items = await asyncio.to_thread(_run_vision_ocr_sync, png_bytes, som_path)
            self.screen_width, self.screen_height = w, h
            self.last_img_width, self.last_img_height = w, h
            self.last_ocr_items = items
            kw = str(req.get("filter") or "").strip()
            filtered = _match_ocr_items(items, kw, exact=bool(req.get("exact", False))) if kw else items
            res_dict: dict[str, Any] = {
                "ok": True,
                "width": w,
                "height": h,
                "count": len(filtered),
                "total_count": len(items),
                "items": filtered,
            }
            if som_path:
                res_dict["som_path"] = str(Path(som_path).expanduser().resolve())
            return res_dict

        elif cmd == "tap-text":
            query = str(req["text"]).strip()
            exact = bool(req.get("exact", False))
            idx = int(req.get("index") or 0)
            offset_x = float(req.get("offset_x") or 0.0)
            offset_y = float(req.get("offset_y") or 0.0)
            hold = float(req.get("hold") or 0.05)

            async with self.web_server._dvt_lock:
                png_bytes = await self.shot.get_screenshot()
            w, h, items = await asyncio.to_thread(_run_vision_ocr_sync, png_bytes, None)
            self.screen_width, self.screen_height = w, h
            self.last_img_width, self.last_img_height = w, h
            self.last_ocr_items = items

            matches = _match_ocr_items(items, query, exact=exact)
            if not matches:
                return {
                    "ok": False,
                    "error": f"屏幕上未找到文字 '{query}'",
                    "visible_texts": [it["text"] for it in items[:40]],
                }
            try:
                chosen = matches[idx]
            except IndexError:
                return {
                    "ok": False,
                    "error": f"找到 {len(matches)} 个匹配项，但 index={idx} 越界",
                    "matches": matches,
                }
            tx = chosen["center"][0] + offset_x
            ty = chosen["center"][1] + offset_y
            hx, hy = self._to_hid_coords(tx, ty)
            tsid = DIGITIZER_SURFACE_MAIN_TOUCHSCREEN
            await self.hid.send_touchscreen(TOUCHSCREEN_STATE_CONTACT, hx, hy, service_id=tsid)
            await asyncio.sleep(hold)
            await self.hid.send_touchscreen(TOUCHSCREEN_STATE_RELEASE, hx, hy, service_id=tsid)
            return {
                "ok": True,
                "query": query,
                "matched_id": chosen["id"],
                "matched_text": chosen["text"],
                "tap": [round(tx), round(ty)],
                "bbox": chosen["bbox"],
                "hid": [hx, hy],
                "matches_count": len(matches),
            }

        elif cmd == "tap-id":
            target_id = int(req["id"])
            hold = float(req.get("hold") or 0.05)
            if not self.last_ocr_items:
                async with self.web_server._dvt_lock:
                    png_bytes = await self.shot.get_screenshot()
                w, h, items = await asyncio.to_thread(_run_vision_ocr_sync, png_bytes, None)
                self.screen_width, self.screen_height = w, h
                self.last_img_width, self.last_img_height = w, h
                self.last_ocr_items = items
            chosen = next((it for it in self.last_ocr_items if it["id"] == target_id), None)
            if not chosen:
                return {"ok": False, "error": f"未找到 OCR id={target_id}，当前共有 {len(self.last_ocr_items)} 个元素"}
            tx, ty = chosen["center"]
            hx, hy = self._to_hid_coords(tx, ty)
            tsid = DIGITIZER_SURFACE_MAIN_TOUCHSCREEN
            await self.hid.send_touchscreen(TOUCHSCREEN_STATE_CONTACT, hx, hy, service_id=tsid)
            await asyncio.sleep(hold)
            await self.hid.send_touchscreen(TOUCHSCREEN_STATE_RELEASE, hx, hy, service_id=tsid)
            return {
                "ok": True,
                "id": target_id,
                "text": chosen["text"],
                "tap": [tx, ty],
                "bbox": chosen["bbox"],
                "hid": [hx, hy],
            }

        elif cmd == "tap":
            x, y = float(req["x"]), float(req["y"])
            hold = float(req.get("hold") or 0.05)
            hx, hy = self._to_hid_coords(x, y)
            tsid = DIGITIZER_SURFACE_MAIN_TOUCHSCREEN
            await self.hid.send_touchscreen(TOUCHSCREEN_STATE_CONTACT, hx, hy, service_id=tsid)
            await asyncio.sleep(hold)
            await self.hid.send_touchscreen(TOUCHSCREEN_STATE_RELEASE, hx, hy, service_id=tsid)
            return {"ok": True, "tap": [x, y], "hid": [hx, hy]}

        elif cmd == "swipe":
            x1, y1 = float(req["x1"]), float(req["y1"])
            x2, y2 = float(req["x2"]), float(req["y2"])
            duration = float(req.get("duration") or 0.35)
            steps = int(req.get("steps") or 25)
            hx1, hy1 = self._to_hid_coords(x1, y1)
            hx2, hy2 = self._to_hid_coords(x2, y2)
            tsid = DIGITIZER_SURFACE_MAIN_TOUCHSCREEN
            frame_interval = duration / max(steps, 1)
            for i in range(steps):
                t = i / steps
                cx = round(hx1 + (hx2 - hx1) * t)
                cy = round(hy1 + (hy2 - hy1) * t)
                await self.hid.send_touchscreen(TOUCHSCREEN_STATE_CONTACT, cx, cy, service_id=tsid)
                await asyncio.sleep(frame_interval)
            await self.hid.send_touchscreen(TOUCHSCREEN_STATE_CONTACT, hx2, hy2, service_id=tsid)
            await self.hid.send_touchscreen(TOUCHSCREEN_STATE_RELEASE, hx2, hy2, service_id=tsid)
            return {"ok": True, "from": [x1, y1], "to": [x2, y2], "duration": duration}

        elif cmd == "back":
            # iOS 标准左边缘右滑返回手势
            w, h = self.last_img_width, self.last_img_height
            x1, y1 = 8.0, round(h * 0.5)
            x2, y2 = round(w * 0.72), round(h * 0.5)
            hx1, hy1 = self._to_hid_coords(x1, y1)
            hx2, hy2 = self._to_hid_coords(x2, y2)
            tsid = DIGITIZER_SURFACE_MAIN_TOUCHSCREEN
            steps = 18
            for i in range(steps):
                t = i / steps
                cx = round(hx1 + (hx2 - hx1) * t)
                cy = round(hy1 + (hy2 - hy1) * t)
                await self.hid.send_touchscreen(TOUCHSCREEN_STATE_CONTACT, cx, cy, service_id=tsid)
                await asyncio.sleep(0.25 / steps)
            await self.hid.send_touchscreen(TOUCHSCREEN_STATE_CONTACT, hx2, hy2, service_id=tsid)
            await self.hid.send_touchscreen(TOUCHSCREEN_STATE_RELEASE, hx2, hy2, service_id=tsid)
            return {"ok": True, "gesture": "back", "from": [x1, y1], "to": [x2, y2]}

        elif cmd == "scroll":
            direction = str(req.get("direction") or "down").lower()
            dist = max(0.1, min(0.8, float(req.get("distance") or 0.38)))
            duration = float(req.get("duration") or 0.38)
            w, h = self.last_img_width, self.last_img_height
            cx, cy = w * 0.5, h * 0.5
            if direction == "down":
                # 向下浏览更多内容：手指从下往上滑
                x1, y1, x2, y2 = cx, h * (0.5 + dist / 2), cx, h * (0.5 - dist / 2)
            elif direction == "up":
                # 向上回到顶部：手指从上往下滑
                x1, y1, x2, y2 = cx, h * (0.5 - dist / 2), cx, h * (0.5 + dist / 2)
            elif direction == "right":
                # 向右浏览：手指从右往左滑
                x1, y1, x2, y2 = w * (0.5 + dist / 2), cy, w * (0.5 - dist / 2), cy
            elif direction == "left":
                # 向左浏览：手指从左往右滑
                x1, y1, x2, y2 = w * (0.5 - dist / 2), cy, w * (0.5 + dist / 2), cy
            else:
                return {"ok": False, "error": f"不支持的滚动方向: {direction}，可选: down/up/left/right"}
            hx1, hy1 = self._to_hid_coords(x1, y1)
            hx2, hy2 = self._to_hid_coords(x2, y2)
            tsid = DIGITIZER_SURFACE_MAIN_TOUCHSCREEN
            steps = 22
            for i in range(steps):
                t = i / steps
                # 使用 ease-out 曲线并在末尾 5 步产生微小非零位移（防止 IOHIDEventSystem 丢弃相同坐标报告），使 UIPanGestureRecognizer 离手速度归零
                ease = 1.0 - (1.0 - t) ** 2
                px = round(hx1 + (hx2 - hx1) * ease)
                py = round(hy1 + (hy2 - hy1) * ease)
                await self.hid.send_touchscreen(TOUCHSCREEN_STATE_CONTACT, px, py, service_id=tsid)
                await asyncio.sleep(duration / steps)
            dx_sign = 1 if hx2 >= hx1 else -1
            dy_sign = 1 if hy2 >= hy1 else -1
            for k in range(1, 6):
                await self.hid.send_touchscreen(
                    TOUCHSCREEN_STATE_CONTACT,
                    max(0, min(65535, hx2 + dx_sign * k * 4)),
                    max(0, min(65535, hy2 + dy_sign * k * 4)),
                    service_id=tsid,
                )
                await asyncio.sleep(0.032)
            await self.hid.send_touchscreen(
                TOUCHSCREEN_STATE_RELEASE,
                max(0, min(65535, hx2 + dx_sign * 20)),
                max(0, min(65535, hy2 + dy_sign * 20)),
                service_id=tsid,
            )
            return {
                "ok": True,
                "scroll": direction,
                "from": [round(x1), round(y1)],
                "to": [round(x2), round(y2)],
            }

        elif cmd == "home":
            async with IndigoHIDService(self.rsd) as indigo:
                await indigo.send_button(0x0C, 0x40, HID_BUTTON_STATE_DOWN)
                await asyncio.sleep(0.05)
                await indigo.send_button(0x0C, 0x40, HID_BUTTON_STATE_UP)
                await asyncio.sleep(0.08)
            return {"ok": True, "button": "home"}

        elif cmd == "launch":
            target = str(req["app"]).strip()
            bundle_id = APP_ALIASES.get(target.lower()) or APP_ALIASES.get(target)
            matched_app_name = target
            async with AppServiceService(self.rsd) as app_svc:
                if not bundle_id:
                    if "." in target and " " not in target:
                        bundle_id = target
                    else:
                        apps = await app_svc.list_apps()
                        for app in apps:
                            name = str(app.get("name", ""))
                            bid = str(app.get("bundleIdentifier", ""))
                            if target.lower() in name.lower() or target.lower() == bid.lower():
                                bundle_id = bid
                                matched_app_name = name
                                break
                if not bundle_id:
                    return {"ok": False, "error": f"未找到名为 '{target}' 的应用，请传入准确的 Bundle ID"}

                # P2 前置自愈：若当前处于息屏或锁屏状态，先自动唤醒/解锁手机再启动应用
                if self.web_server and (self.web_server._is_locked or self.web_server._is_screen_blanked):
                    await self.web_server._handle_unlock(b"{}")
                    for _ in range(12):
                        if not self.web_server._is_locked:
                            break
                        await asyncio.sleep(0.15)

                # P2 安全护栏：若启动的是银行/金融等反共享敏感 App，自动切换为隐身无共享模式 (stream off)
                auto_stealth_triggered = False
                cfg = load_config()
                if cfg.get("auto_stealth_on_sensitive_app", True) and not req.get("no_auto_stealth", False):
                    stealth_list = [str(x).lower() for x in cfg.get("stealth_apps", []) if x]
                    haystack = f"{target} {matched_app_name} {bundle_id}".lower()
                    if any(kw in haystack for kw in stealth_list):
                        if self.web_server and not self.web_server._stealth_mode:
                            await self.web_server.set_stealth_mode(True)
                            auto_stealth_triggered = True

                res = await app_svc.launch_application(bundle_id, [], kill_existing=bool(req.get("kill", False)))
                out: dict[str, Any] = {
                    "ok": True,
                    "bundle_id": bundle_id,
                    "stealth_mode": bool(self.web_server._stealth_mode) if self.web_server else False,
                    "result": res,
                }
                if auto_stealth_triggered:
                    out["auto_stealth_activated"] = True
                return out

        elif cmd == "apps":
            keyword = str(req.get("filter") or "").strip().lower()
            async with AppServiceService(self.rsd) as app_svc:
                apps = await app_svc.list_apps()
            simplified = []
            for a in apps:
                if req.get("user_only", True) and a.get("isInternal", False):
                    continue
                name = a.get("name", "")
                bid = a.get("bundleIdentifier", "")
                if keyword and keyword not in name.lower() and keyword not in bid.lower():
                    continue
                simplified.append({"name": name, "bundle_id": bid, "version": a.get("version")})
            return {"ok": True, "count": len(simplified), "apps": simplified}

        elif cmd == "button":
            btn_name = str(req["name"]).lower()
            buttons = {
                "home": (0x0C, 0x40, 0.05),
                "lock": (0x0C, 0x30, 0.5),
                "power": (0x0C, 0x30, 0.5),
                "volume-up": (0x0C, 0xE9, 0.05),
                "volume-down": (0x0C, 0xEA, 0.05),
                "mute": (0x0C, 0xE2, 0.05),
                "siri": (0x0C, 0xCF, 1.0),
            }
            if btn_name not in buttons:
                return {"ok": False, "error": f"不支持的按键: {btn_name}，可选: {list(buttons.keys())}"}
            usage_page, usage_code, hold = buttons[btn_name]
            async with IndigoHIDService(self.rsd) as indigo:
                await indigo.send_button(usage_page, usage_code, HID_BUTTON_STATE_DOWN)
                await asyncio.sleep(hold)
                await indigo.send_button(usage_page, usage_code, HID_BUTTON_STATE_UP)
                await asyncio.sleep(0.08)
            return {"ok": True, "button": btn_name}

        elif cmd == "lock":
            async with IndigoHIDService(self.rsd) as indigo:
                await indigo.send_button(0x0C, 0x30, HID_BUTTON_STATE_DOWN)
                await asyncio.sleep(0.5)
                await indigo.send_button(0x0C, 0x30, HID_BUTTON_STATE_UP)
                await asyncio.sleep(0.08)
            return {"ok": True, "locked": True}

        elif cmd == "unlock":
            passcode = str(req.get("passcode") or "").strip()
            if not passcode:
                cfg = load_config()
                passcode = str(cfg.get("passcode") or os.environ.get("IOS_PASSCODE") or "").strip()
            # 确保键盘通道可用并直接触发解锁序列
            await self.web_server._ensure_keyboard()
            await self.web_server._handle_unlock(json.dumps({"passcode": passcode}).encode())
            # 轮询等待解锁完成（最多等 4.5 秒）
            for _ in range(22):
                await asyncio.sleep(0.2)
                if not bool(self.web_server._is_locked):
                    break
            # 如果仍显示锁定，尝试备用降级解锁：上滑调出密码盘后直接输入数字
            if bool(self.web_server._is_locked) and passcode:
                # 重新上滑唤出密码盘
                x = 32768
                await self.hid.send_touchscreen(TOUCHSCREEN_STATE_CONTACT, x, 58000, service_id=DIGITIZER_SURFACE_MAIN_TOUCHSCREEN)
                for i in range(1, 13):
                    await asyncio.sleep(0.02)
                    await self.hid.send_touchscreen(
                        TOUCHSCREEN_STATE_CONTACT,
                        x,
                        round(58000 + (14000 - 58000) * (i / 12)),
                        service_id=DIGITIZER_SURFACE_MAIN_TOUCHSCREEN,
                    )
                await self.hid.send_touchscreen(TOUCHSCREEN_STATE_RELEASE, x, 14000, service_id=DIGITIZER_SURFACE_MAIN_TOUCHSCREEN)
                await asyncio.sleep(0.4)
                # 连按 6 次 Backspace 清空可能输入的一半错误位
                kb_id = self.web_server._kb_service_id
                for _ in range(6):
                    await self.hid.send_keyboard(kb_id, (KEY_BACKSPACE,))
                    await asyncio.sleep(0.02)
                    await self.hid.send_keyboard(kb_id, ())
                    await asyncio.sleep(0.02)
                await asyncio.sleep(0.3)
                for ch in passcode:
                    u = ASCII_TO_HID.get(ch)
                    if u is not None:
                        await self.hid.send_keyboard(kb_id, (u,))
                        await asyncio.sleep(0.05)
                        await self.hid.send_keyboard(kb_id, ())
                        await asyncio.sleep(0.05)
                for _ in range(15):
                    await asyncio.sleep(0.2)
                    if not bool(self.web_server._is_locked):
                        break

            return {
                "ok": True,
                "locked": bool(self.web_server._is_locked),
                "unlocked": not bool(self.web_server._is_locked),
            }

        elif cmd == "ensure-unlocked":
            ws = self.web_server
            if ws and not ws._is_locked and not ws._is_screen_blanked:
                return {"ok": True, "locked": False, "already_unlocked": True}
            passcode = str(req.get("passcode") or "").strip()
            await ws._handle_unlock(json.dumps({"passcode": passcode}).encode())
            for _ in range(15):
                if not ws._is_locked:
                    break
                await asyncio.sleep(0.15)
            return {
                "ok": not bool(ws._is_locked),
                "locked": bool(ws._is_locked),
                "already_unlocked": False,
            }

        elif cmd == "copy":
            text = str(req["text"])
            async with PasteboardService(self.rsd) as pb:
                await pb.set([text_item(text)], GENERAL_PASTEBOARD)
            return {"ok": True, "copied": text}

        elif cmd == "paste":
            async with PasteboardService(self.rsd) as pb:
                snap = await pb.get(GENERAL_PASTEBOARD)
            return {"ok": True, "text": snapshot_text(snap)}

        elif cmd == "hotkey":
            combo = str(req["combo"]).strip().lower()
            parts = [p.strip() for p in combo.replace("-", "+").split("+") if p.strip()]
            mod_map = {
                "ctrl": 0xE0,
                "control": 0xE0,
                "shift": 0xE1,
                "alt": 0xE2,
                "option": 0xE2,
                "opt": 0xE2,
                "cmd": 0xE3,
                "command": 0xE3,
                "gui": 0xE3,
                "meta": 0xE3,
            }
            special_map = {
                "enter": KEY_ENTER,
                "return": KEY_ENTER,
                "backspace": KEY_BACKSPACE,
                "delete": KEY_BACKSPACE,
                "tab": KEY_TAB,
                "esc": KEY_ESC,
                "escape": KEY_ESC,
                "space": 0x2C,
                "up": KEY_UP,
                "down": KEY_DOWN,
                "left": KEY_LEFT,
                "right": KEY_RIGHT,
            }
            mods: list[int] = []
            keys: list[int] = []
            for p in parts:
                if p in mod_map:
                    mods.append(mod_map[p])
                elif p in special_map:
                    keys.append(special_map[p])
                elif len(p) == 1 and p in ASCII_TO_HID:
                    u, needs_shift = ASCII_TO_HID[p]
                    if needs_shift and 0xE1 not in mods:
                        mods.append(0xE1)
                    keys.append(u)
                else:
                    return {"ok": False, "error": f"无法解析快捷键组合 '{combo}' 中的 '{p}'"}
            await self.web_server._ensure_keyboard()
            kb_id = self.web_server._kb_service_id
            # 必须先单独按下修饰键 (0xE0..0xE7)，再按下主键，否则 backboardd 从低位扫描 240-bit 位图时会先触发普通按键
            if mods:
                await self.hid.send_keyboard(kb_id, tuple(mods))
                await asyncio.sleep(0.035)
            await self.hid.send_keyboard(kb_id, tuple(mods + keys))
            await asyncio.sleep(0.045)
            if mods:
                await self.hid.send_keyboard(kb_id, tuple(mods))
                await asyncio.sleep(0.025)
            await self.hid.send_keyboard(kb_id, ())
            await asyncio.sleep(0.03)
            await self.web_server._detach_keyboard()
            return {"ok": True, "hotkey": combo, "usages": mods + keys}

        elif cmd == "clear-text":
            await self.web_server._ensure_keyboard()
            kb_id = self.web_server._kb_service_id
            # Cmd + A 全选 (先按 0xE3，再按 0xE3+0x04) -> Backspace 删除
            await self.hid.send_keyboard(kb_id, (0xE3,))
            await asyncio.sleep(0.035)
            await self.hid.send_keyboard(kb_id, (0xE3, 0x04))
            await asyncio.sleep(0.045)
            await self.hid.send_keyboard(kb_id, (0xE3,))
            await asyncio.sleep(0.025)
            await self.hid.send_keyboard(kb_id, ())
            await asyncio.sleep(0.04)
            await self.hid.send_keyboard(kb_id, (KEY_BACKSPACE,))
            await asyncio.sleep(0.04)
            await self.hid.send_keyboard(kb_id, ())
            await asyncio.sleep(0.03)
            await self.web_server._detach_keyboard()
            return {"ok": True, "cleared": True}

        elif cmd == "input":
            text = str(req["text"])
            tapped_coord: Optional[list[int]] = None
            tsid = DIGITIZER_SURFACE_MAIN_TOUCHSCREEN

            # 1. 可选：通过 OCR 文本标签或 (x, y) 坐标先点击输入框聚焦
            target_label = str(req.get("text_target") or "").strip()
            if target_label:
                async with self.web_server._dvt_lock:
                    png_bytes = await self.shot.get_screenshot()
                w, h, items = await asyncio.to_thread(_run_vision_ocr_sync, png_bytes, None)
                self.screen_width, self.screen_height = w, h
                self.last_img_width, self.last_img_height = w, h
                self.last_ocr_items = items
                matches = _match_ocr_items(items, target_label, exact=False)
                if not matches:
                    return {
                        "ok": False,
                        "error": f"未找到目标输入框文字 '{target_label}'",
                        "visible_texts": [it["text"] for it in items[:40]],
                    }
                chosen = matches[int(req.get("index") or 0)]
                tx, ty = chosen["center"]
                hx, hy = self._to_hid_coords(tx, ty)
                await self.hid.send_touchscreen(TOUCHSCREEN_STATE_CONTACT, hx, hy, service_id=tsid)
                await asyncio.sleep(0.05)
                await self.hid.send_touchscreen(TOUCHSCREEN_STATE_RELEASE, hx, hy, service_id=tsid)
                tapped_coord = [tx, ty]
                await asyncio.sleep(0.32)
            elif req.get("x") is not None and req.get("y") is not None:
                tx, ty = float(req["x"]), float(req["y"])
                hx, hy = self._to_hid_coords(tx, ty)
                await self.hid.send_touchscreen(TOUCHSCREEN_STATE_CONTACT, hx, hy, service_id=tsid)
                await asyncio.sleep(0.05)
                await self.hid.send_touchscreen(TOUCHSCREEN_STATE_RELEASE, hx, hy, service_id=tsid)
                tapped_coord = [round(tx), round(ty)]
                await asyncio.sleep(0.32)

            await self.web_server._ensure_keyboard()
            kb_id = self.web_server._kb_service_id

            # 2. 可选：先全选清空原有内容 (Cmd + A -> Backspace)
            if req.get("clear", False):
                await self.hid.send_keyboard(kb_id, (0xE3,))
                await asyncio.sleep(0.035)
                await self.hid.send_keyboard(kb_id, (0xE3, 0x04))
                await asyncio.sleep(0.045)
                await self.hid.send_keyboard(kb_id, (0xE3,))
                await asyncio.sleep(0.025)
                await self.hid.send_keyboard(kb_id, ())
                await asyncio.sleep(0.04)
                await self.hid.send_keyboard(kb_id, (KEY_BACKSPACE,))
                await asyncio.sleep(0.04)
                await self.hid.send_keyboard(kb_id, ())
                await asyncio.sleep(0.05)

            # 3. 写入系统剪贴板并发送硬件键盘 Cmd + V (先按 0xE3，再按 0xE3+0x19) 直接粘贴中英文
            async with PasteboardService(self.rsd) as pb:
                await pb.set([text_item(text)], GENERAL_PASTEBOARD)
            await asyncio.sleep(0.05)
            await self.hid.send_keyboard(kb_id, (0xE3,))
            await asyncio.sleep(0.035)
            await self.hid.send_keyboard(kb_id, (0xE3, 0x19))
            await asyncio.sleep(0.05)
            await self.hid.send_keyboard(kb_id, (0xE3,))
            await asyncio.sleep(0.025)
            await self.hid.send_keyboard(kb_id, ())
            await asyncio.sleep(0.08)

            # 4. 可选：发送回车键提交
            if req.get("submit", False):
                await self.hid.send_keyboard(kb_id, (KEY_ENTER,))
                await asyncio.sleep(0.04)
                await self.hid.send_keyboard(kb_id, ())
                await asyncio.sleep(0.04)

            await self.web_server._detach_keyboard()
            return {
                "ok": True,
                "input": text,
                "focused_at": tapped_coord,
                "cleared": bool(req.get("clear", False)),
                "submitted": bool(req.get("submit", False)),
            }

        elif cmd == "type":
            text = str(req["text"])
            await self.web_server._ensure_keyboard()
            kb_id = self.web_server._kb_service_id
            for ch in text:
                mapping = ASCII_TO_HID.get(ch)
                if mapping is None:
                    continue
                usage_code, needs_shift = mapping
                if needs_shift:
                    await self.hid.send_keyboard(kb_id, (KEY_LEFT_SHIFT,))
                    await asyncio.sleep(0.025)
                    await self.hid.send_keyboard(kb_id, (KEY_LEFT_SHIFT, usage_code))
                    await asyncio.sleep(0.03)
                    await self.hid.send_keyboard(kb_id, (KEY_LEFT_SHIFT,))
                    await asyncio.sleep(0.015)
                else:
                    await self.hid.send_keyboard(kb_id, (usage_code,))
                    await asyncio.sleep(0.03)
                await self.hid.send_keyboard(kb_id, ())
                await asyncio.sleep(0.015)
            await self.web_server._detach_keyboard()
            return {"ok": True, "typed": text}

        elif cmd == "key":
            key_name = str(req["name"]).lower()
            key_map = {
                "enter": KEY_ENTER,
                "return": KEY_ENTER,
                "backspace": KEY_BACKSPACE,
                "tab": KEY_TAB,
                "esc": KEY_ESC,
                "up": KEY_UP,
                "down": KEY_DOWN,
                "left": KEY_LEFT,
                "right": KEY_RIGHT,
            }
            if key_name not in key_map:
                return {"ok": False, "error": f"不支持的按键: {key_name}，可选: {list(key_map.keys())}"}
            await self.web_server._ensure_keyboard()
            kb_id = self.web_server._kb_service_id
            count = int(req.get("count") or 1)
            for _ in range(count):
                await self.hid.send_keyboard(kb_id, (key_map[key_name],))
                await asyncio.sleep(0.03)
                await self.hid.send_keyboard(kb_id, ())
                await asyncio.sleep(0.02)
            await self.web_server._detach_keyboard()
            return {"ok": True, "key": key_name, "count": count}

        else:
            return {"ok": False, "error": f"未知命令: {cmd}"}


async def run_daemon(udid: Optional[str] = None) -> None:
    # 预加载 Apple Vision 框架，消除首次 OCR 的模块导入延迟
    with contextlib.suppress(Exception):
        import Vision as _vision_preload  # noqa: F401
    daemon = IOSDaemon(udid=udid)
    sock_path = Path(SOCK_PATH)
    if sock_path.exists():
        sock_path.unlink()

    Path(PID_PATH).write_text(str(os.getpid()))
    stop_event = asyncio.Event()
    last_activity_t = time.monotonic()
    idle_timeout_sec = 180.0

    async def client_connected(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal last_activity_t
        last_activity_t = time.monotonic()
        try:
            data = await reader.readline()
            if not data:
                return
            req = json.loads(data.decode("utf-8"))
            if req.get("cmd") == "stop":
                if sock_path.exists():
                    sock_path.unlink()
                await daemon.close_session()
                writer.write((json.dumps({"ok": True, "msg": "daemon stopping"}) + "\n").encode("utf-8"))
                await writer.drain()
                writer.close()
                stop_event.set()
                return
            res = await daemon.handle_request(req)
            writer.write((json.dumps(res, ensure_ascii=False) + "\n").encode("utf-8"))
            await writer.drain()
        except Exception as e:
            err = {"ok": False, "error": str(e)}
            writer.write((json.dumps(err, ensure_ascii=False) + "\n").encode("utf-8"))
            await writer.drain()
        finally:
            writer.close()

    server = await asyncio.start_unix_server(client_connected, path=SOCK_PATH)
    # 预热连接，使第一次命令也达到毫秒级
    try:
        async with daemon.lock:
            await daemon.ensure_connected()
    except Exception as e:
        print(f"Pre-connect warning: {e}", file=sys.stderr, flush=True)

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    async def idle_watchdog() -> None:
        while not stop_event.is_set():
            await asyncio.sleep(15.0)
            if time.monotonic() - last_activity_t >= idle_timeout_sec:
                stop_event.set()
                return

    watchdog_task = asyncio.create_task(idle_watchdog())
    try:
        async with server:
            await stop_event.wait()
    finally:
        watchdog_task.cancel()
        await daemon.close_session()
        if sock_path.exists():
            sock_path.unlink()
        if Path(PID_PATH).exists():
            Path(PID_PATH).unlink()


def send_to_daemon(req: dict[str, Any], timeout: float = 30.0) -> Optional[dict[str, Any]]:
    if not Path(SOCK_PATH).exists():
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(SOCK_PATH)
            s.sendall((json.dumps(req) + "\n").encode("utf-8"))
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
            return json.loads(buf.decode("utf-8"))
    except (ConnectionRefusedError, FileNotFoundError, OSError):
        return None


def ensure_daemon_started() -> None:
    res = send_to_daemon({"cmd": "status"}, timeout=3.0)
    if res is not None and res.get("ok"):
        return
    if res is not None and not res.get("ok") and "pymobiledevice3" in str(res.get("error", "")):
        with contextlib.suppress(Exception):
            send_to_daemon({"cmd": "stop"}, timeout=2.0)
    # 自动在后台拉起常驻守护进程 (优先使用仓库 pymobiledevice3 venv python)
    py_exec = str(Path(__file__).resolve().parents[2] / ".venv" / "bin" / "python")
    if not os.path.exists(py_exec):
        py_exec = sys.executable
    log_file = open(LOG_PATH, "a", encoding="utf-8")
    subprocess.Popen(
        [py_exec, str(Path(__file__).resolve()), "daemon"],
        stdout=log_file,
        stderr=log_file,
        start_new_session=True,
    )
    deadline = time.time() + 12.0
    while time.time() < deadline:
        if Path(SOCK_PATH).exists():
            res = send_to_daemon({"cmd": "status"}, timeout=10.0)
            if res is not None and res.get("ok"):
                return
        time.sleep(0.15)
    raise RuntimeError(f"守护进程启动超时，请检查日志: {LOG_PATH}")


def main() -> None:
    parser = argparse.ArgumentParser(description="毫秒级 iOS 无线自动化控制工具 (CoreDeviceProxy + Universal HID)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("daemon", help="在当前进程运行后台守护服务")
    sub.add_parser("stop", help="停止后台常驻隧道守护进程")
    sub.add_parser("status", help="查看当前无线连接状态与屏幕尺寸")
    sub.add_parser("setup", help="首次插线或手机重启后一键初始化 (开启Wi-Fi连接 + 显示开发者模式 + 挂载DDI镜像)")

    p_web = sub.add_parser("web", aliases=["mirror"], help="打开 60fps 网页实时投屏与鼠标键盘远控台 (http://127.0.0.1:18080)")
    p_web.add_argument("--no-open", action="store_true", help="仅确保服务启动并输出网址，不自动弹出浏览器窗口")

    p_stream = sub.add_parser("stream", help="开启/关闭视频流 (stream off 进入隐身模式消除手机顶部屏幕共享图标，网页自动切换为 DVT 实时画面且仍可触控操作)")
    p_stream.add_argument("action", nargs="?", choices=["on", "off", "toggle", "status"], default="status", help="on 开启60fps视频流 / off 关闭视频流(去共享标) / toggle 切换 / status 查看状态")

    p_shot = sub.add_parser("screenshot", help="极速截取手机屏幕 (~180ms)")
    p_shot.add_argument("path", nargs="?", default="/tmp/ios_screen.png", help="保存路径 (.png 或 .jpg)")
    p_shot.add_argument("--scale", type=float, default=1.0, help="缩放比例 (例如 0.5 可将图片缩小一半加速 AI 识别)")

    p_ocr = sub.add_parser("ocr", help="使用 macOS 原生 Apple Vision 框架极速识别屏幕全部文字与坐标 (~200ms)")
    p_ocr.add_argument("--filter", default="", help="仅返回包含该关键字的文字项")
    p_ocr.add_argument("--exact", action="store_true", help="精确匹配关键字")
    p_ocr.add_argument("--save-som", default="", help="可选：保存带红色边框和 #id 编号标注的图片路径 (如 /tmp/ios_som.jpg)")

    p_tap_text = sub.add_parser("tap-text", help="截屏并通过 Apple Vision OCR 查找屏幕文字直接点击 (~350ms，无需手动估算像素坐标)")
    p_tap_text.add_argument("text", help="要点击的目标屏幕文字 (如 '搜索' / '微信' / '确定')")
    p_tap_text.add_argument("--index", type=int, default=0, help="当存在多个同名文字时选择第几个 (0 为第一个，-1 为最后一个)")
    p_tap_text.add_argument("--exact", action="store_true", help="要求文字完全相等 (默认优先完全相等，其次包含匹配)")
    p_tap_text.add_argument("--offset-x", type=float, default=0.0, help="相对于文字中心点的 X 像素偏移")
    p_tap_text.add_argument("--offset-y", type=float, default=0.0, help="相对于文字中心点的 Y 像素偏移")
    p_tap_text.add_argument("--hold", type=float, default=0.05, help="按住时长(秒)")

    p_tap_id = sub.add_parser("tap-id", help="按最近一次 ocr 输出的元素编号 (#id) 直接点击")
    p_tap_id.add_argument("id", type=int, help="OCR 元素编号 (1, 2, ...)")
    p_tap_id.add_argument("--hold", type=float, default=0.05, help="按住时长(秒)")

    p_tap = sub.add_parser("tap", help="点击屏幕坐标 (支持截图上的像素坐标 或 0..1 归一化比例坐标)")
    p_tap.add_argument("x", type=float, help="X 坐标")
    p_tap.add_argument("y", type=float, help="Y 坐标")
    p_tap.add_argument("--hold", type=float, default=0.05, help="按住时长(秒)")

    p_swipe = sub.add_parser("swipe", help="滑动/拖拽屏幕")
    p_swipe.add_argument("x1", type=float, help="起点 X")
    p_swipe.add_argument("y1", type=float, help="起点 Y")
    p_swipe.add_argument("x2", type=float, help="终点 X")
    p_swipe.add_argument("y2", type=float, help="终点 Y")
    p_swipe.add_argument("--duration", type=float, default=0.35, help="滑动耗时(秒)")
    p_swipe.add_argument("--steps", type=int, default=25, help="插值步数")

    sub.add_parser("back", help="iOS 标准左边缘右滑返回上一页手势")
    sub.add_parser("home", help="按下 Home 键直接返回手机主屏幕桌面")

    p_scroll = sub.add_parser("scroll", help="语义化滚动屏幕 (down 向下看更多内容 / up 向上回顶部 / left / right)")
    p_scroll.add_argument("direction", nargs="?", choices=["down", "up", "left", "right"], default="down", help="滚动方向 (默认 down)")
    p_scroll.add_argument("--distance", type=float, default=0.28, help="滑动占屏幕比例 (0.1~0.8，默认 0.28)")
    p_scroll.add_argument("--duration", type=float, default=0.38, help="滑动耗时(秒，默认 0.38)")

    p_launch = sub.add_parser("launch", help="直接启动应用 (支持中文名如 '微信'/'设置'/'小红书' 或 Bundle ID，敏感银行App自动切隐身模式)")
    p_launch.add_argument("app", help="应用名称或 Bundle ID")
    p_launch.add_argument("--kill", action="store_true", help="若已在运行则先重启应用")
    p_launch.add_argument("--no-auto-stealth", action="store_true", help="禁用敏感应用自动切换隐身模式")

    p_apps = sub.add_parser("apps", help="列出已安装的应用")
    p_apps.add_argument("--filter", default="", help="按名称或 Bundle ID 过滤")
    p_apps.add_argument("--all", action="store_true", help="包含系统内部应用")

    p_btn = sub.add_parser("button", help="按下物理按键 (home / lock / volume-up / volume-down / mute / siri)")
    p_btn.add_argument("name", help="按键名称 (例如 home 回桌面, lock 锁屏/亮屏)")

    sub.add_parser("lock", help="一键锁屏 (按下电源键息屏锁定手机)")

    p_unlock = sub.add_parser("unlock", help="唤醒黑屏/锁屏状态下的手机并自动上滑输入锁屏密码解锁")
    p_unlock.add_argument("passcode", nargs="?", default="", help="手机锁屏密码 (若已保存在配置或网页端解锁过，可省略)")

    p_ensure_unlock = sub.add_parser("ensure-unlocked", help="确保手机处于已解锁亮屏状态 (若已解锁则 1ms 立即返回，若锁屏则自动解锁并校验)")
    p_ensure_unlock.add_argument("passcode", nargs="?", default="", help="可选锁屏密码 (默认读取 ~/.config/ios-driver/config.json)")

    p_cfg = sub.add_parser("config", help="查看或配置锁屏密码与敏感防共享 App 名单 (~/.config/ios-driver/config.json)")
    p_cfg.add_argument("--set-passcode", default=None, help="保存默认锁屏密码 (权限 0600)")
    p_cfg.add_argument("--add-stealth-app", default="", help="添加自动触发隐身模式 (stream off) 的敏感应用名或 Bundle ID 关键字")
    p_cfg.add_argument("--remove-stealth-app", default="", help="移除敏感应用关键字")
    p_cfg.add_argument("--auto-stealth", choices=["on", "off"], default=None, help="开启/关闭启动敏感应用时自动进入隐身模式")

    p_input = sub.add_parser("input", help="一键向输入框输入任意中英文/符号 (可选聚焦坐标或OCR标签 + 可选清空 + 剪贴板写入 + Cmd+V 硬件直粘 + 可选回车)")
    p_input.add_argument("text", help="要输入的中英文文本")
    p_input.add_argument("--x", type=float, default=None, help="可选：输入框 X 坐标 (先点击聚焦再粘贴)")
    p_input.add_argument("--y", type=float, default=None, help="可选：输入框 Y 坐标")
    p_input.add_argument("--text-target", default="", help="可选：通过 OCR 查找并点击该文字聚焦输入框 (如 '搜索')")
    p_input.add_argument("--index", type=int, default=0, help="使用 --text-target 时的匹配序号")
    p_input.add_argument("--clear", action="store_true", help="粘贴前先发送 Cmd+A 与 Backspace 清空输入框原有内容")
    p_input.add_argument("--submit", action="store_true", help="粘贴后自动按下 Enter 回车键提交")

    p_hotkey = sub.add_parser("hotkey", help="发送硬件键盘组合快捷键 (如 cmd+v / cmd+a / cmd+c / cmd+x / cmd+z)")
    p_hotkey.add_argument("combo", help="组合键名称 (如 cmd+v)")

    sub.add_parser("clear-text", help="发送 Cmd+A + Backspace 一键清空当前聚焦的输入框")

    p_copy = sub.add_parser("copy", help="将文字(支持中文)直接写入手机剪贴板")
    p_copy.add_argument("text", help="要复制的文本")

    sub.add_parser("paste", help="读取手机当前剪贴板文本")

    p_type = sub.add_parser("type", help="通过虚拟 HID 键盘输入英文/数字字符")
    p_type.add_argument("text", help="要输入的 ASCII 文本")

    p_key = sub.add_parser("key", help="按下键盘功能键 (enter / backspace / tab / esc / up / down / left / right)")
    p_key.add_argument("name", help="按键名")
    p_key.add_argument("--count", type=int, default=1, help="连按次数")

    args = parser.parse_args()

    if args.cmd == "daemon":
        asyncio.run(run_daemon())
        return

    if args.cmd == "setup":
        repo_pmd3 = Path(__file__).resolve().parents[2] / ".venv" / "bin" / "pymobiledevice3"
        pmd3 = str(repo_pmd3) if repo_pmd3.exists() else "pymobiledevice3"
        print("1. 开启 Wi-Fi 无线连接...")
        subprocess.run([pmd3, "lockdown", "wifi-connections", "on"], check=False)
        print("2. 显示开发者模式菜单入口...")
        subprocess.run([pmd3, "amfi", "reveal-developer-mode"], check=False)
        print("3. 挂载开发者磁盘镜像 (DDI)...")
        subprocess.run([pmd3, "mounter", "auto-mount"], check=True)
        print("4. 当前已连接设备列表 (看到 ConnectionType: Network 即可拔掉数据线):")
        subprocess.run([pmd3, "usbmux", "list"], check=False)
        return

    if args.cmd == "stop":
        res = send_to_daemon({"cmd": "stop"})
        print(json.dumps(res or {"ok": True, "msg": "daemon not running"}, ensure_ascii=False, indent=2))
        return

    ensure_daemon_started()
    req = vars(args).copy()
    if args.cmd == "apps":
        req["user_only"] = not args.all
    res = send_to_daemon(req)
    if res is None:
        # 守护进程可能因异常卡死或不可响应，自动清理并拉起新进程重试一次
        with contextlib.suppress(Exception):
            send_to_daemon({"cmd": "stop"}, timeout=2.0)
        time.sleep(0.5)
        ensure_daemon_started()
        res = send_to_daemon(req)
    if args.cmd in ("web", "mirror") and res and res.get("ok") and not getattr(args, "no_open", False):
        webbrowser.open(WEB_URL)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if not res or not res.get("ok"):
        sys.exit(1)


if __name__ == "__main__":
    main()
