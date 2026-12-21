#!/usr/bin/env python3
r"""
auto-video-remake (V6) 全自动无限画布引擎（GitHub 便携版）

功能：
  1. 同画布横向按列铺开多组任务（多张四宫格改图 或 多段视频，每列间隔 x=1300，零重叠）。
  2. 支持自动点击「生成图片 / 生成视频」（button.drawer-submit），多组并发生成，带积分不足即时检测。
  3. 自动轮询任务状态 + 抓取 CDN 成品直链并无损下载到本地目录。
  4. 支持四宫格（2×2）/ 两宫格（1×2）拼图生成（--make-grid）与改图结果自动裁切回独立单图（--split-grid）。
  5. 支持多段视频下载后自动无损拼接为完整成片（--concat-out，优先 NVIDIA h264_nvenc，自动降级 libx264）。
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from playwright.sync_api import sync_playwright, Page, TimeoutError as PwTimeoutError

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}
DASHBOARD_URL = "https://wp.quantv.com/dashboard"


def resolve_profile_dir() -> Path:
    env_dir = os.environ.get("WP_CANVAS_PROFILE")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    legacy_dir = Path(r"C:\1gemini Lj\wp_quantv_auto\profile")
    if legacy_dir.exists():
        return legacy_dir
    return Path.home() / ".auto-video-remake" / "profile"


def natural_key(name: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def is_canvas_txt(path: Path) -> bool:
    if path.suffix.lower() != ".txt":
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return isinstance(data, dict) and data.get("__canvas") == "da-ai-canvas"
    except Exception:
        return False


def make_grid_image(image_paths: List[Path], out_path: Path) -> Path:
    """将 2–4 张同比例参考帧无边框拼成 1×2 或 2×2 拼图（最多 4 格，防止 1K 变糊）。"""
    from PIL import Image

    if not image_paths:
        raise ValueError("make_grid_image 需要至少 1 张图片")
    if len(image_paths) > 4:
        raise ValueError("单张拼图最多 4 个分镜（2×2 四宫格），超过 4 张请拆成多组！")

    imgs = [Image.open(p).convert("RGB") for p in image_paths]
    cw, ch = imgs[0].size
    resized = [im.resize((cw, ch), Image.Resampling.LANCZOS) for im in imgs]

    if len(resized) == 1:
        canvas = resized[0]
    elif len(resized) == 2:
        canvas = Image.new("RGB", (cw * 2, ch), (0, 0, 0))
        canvas.paste(resized[0], (0, 0))
        canvas.paste(resized[1], (cw, 0))
    else:
        canvas = Image.new("RGB", (cw * 2, ch * 2), (0, 0, 0))
        for im, pos in zip(resized, [(0, 0), (cw, 0), (0, ch), (cw, ch)]):
            canvas.paste(im, pos)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, quality=95)
    print(f"GRID_READY | {len(resized)}格 | {canvas.size[0]}x{canvas.size[1]} | {out_path}", flush=True)
    return out_path


def split_grid_image(grid_path: Path, out_dir: Path, layout: str = "2x2", max_cells: int = 4) -> List[Path]:
    """将 Image 2 生成的 2×2 或 1×2 拼图裁切回独立单图（轻微内缩 1% 裁净接缝）。"""
    from PIL import Image

    im = Image.open(grid_path).convert("RGB")
    w, h = im.size
    cols, rows = (2, 1) if layout == "1x2" else (2, 2)
    cw, ch = w / cols, h / rows
    pad_x, pad_y = max(2, int(cw * 0.01)), max(2, int(ch * 0.01))

    out_dir.mkdir(parents=True, exist_ok=True)
    saved: List[Path] = []
    idx = 0
    for r in range(rows):
        for c in range(cols):
            idx += 1
            if idx > max_cells:
                break
            x0 = int(c * cw) + (pad_x if c > 0 else 0)
            y0 = int(r * ch) + (pad_y if r > 0 else 0)
            x1 = int((c + 1) * cw) - (pad_x if c < cols - 1 else 0)
            y1 = int((r + 1) * ch) - (pad_y if r < rows - 1 else 0)
            out_file = out_dir / f"{grid_path.stem}_cell{idx:02d}.png"
            im.crop((x0, y0, x1, y1)).save(out_file)
            saved.append(out_file)
    return saved


def concat_videos(video_paths: List[Path], out_mp4: Path) -> Path:
    """无缝拼接多段成片（优先 NVIDIA h264_nvenc，自动降级 libx264）。"""
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    if len(video_paths) == 1:
        shutil.copy2(video_paths[0], out_mp4)
        print(f"CONCAT_READY | 1段直出 | {out_mp4}", flush=True)
        return out_mp4

    inputs = []
    for vp in video_paths:
        inputs.extend(["-i", str(vp)])
    n = len(video_paths)
    filter_complex = "".join(f"[{i}:v:0][{i}:a:0]" for i in range(n)) + f"concat=n={n}:v=1:a=1[v][a]"

    for vcodec, extra in [
        ("h264_nvenc", ["-preset", "p4", "-cq", "18"]),
        ("libx264", ["-preset", "fast", "-crf", "18"]),
    ]:
        cmd = [
            "ffmpeg", "-y", *inputs,
            "-filter_complex", filter_complex,
            "-map", "[v]", "-map", "[a]",
            "-c:v", vcodec, *extra, "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
            str(out_mp4),
        ]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if res.returncode == 0 and out_mp4.exists() and out_mp4.stat().st_size > 10000:
            print(f"CONCAT_READY | {n}段拼接 ({vcodec}) | {out_mp4}", flush=True)
            return out_mp4

    filter_v = "".join(f"[{i}:v:0]" for i in range(n)) + f"concat=n={n}:v=1:a=0[v]"
    subprocess.run(
        [
            "ffmpeg", "-y", *inputs,
            "-filter_complex", filter_v,
            "-map", "[v]", "-c:v", "libx264", "-preset", "fast", "-crf", "18",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            str(out_mp4),
        ],
        check=True,
    )
    print(f"CONCAT_READY | {n}段无音轨拼接 | {out_mp4}", flush=True)
    return out_mp4


def collect_segments(root_dir: Path) -> List[Tuple[str, Path, List[Path], List[Path]]]:
    if not root_dir.exists() or not root_dir.is_dir():
        raise FileNotFoundError(f"目录不存在: {root_dir}")

    def extract_name_from_txt(txt_path: Path, fallback: str) -> str:
        try:
            data = json.loads(txt_path.read_text(encoding="utf-8"))
            for node in data.get("nodes", []):
                if node.get("kind") == "text" and node.get("title"):
                    t = str(node["title"]).strip()
                    return t.split("·", 1)[1].strip() if "·" in t else t
        except Exception:
            pass
        return fallback

    root_txts = [p for p in sorted(root_dir.iterdir(), key=lambda x: natural_key(x.name)) if p.is_file() and is_canvas_txt(p)]
    if root_txts:
        txt_path = root_txts[0]
        imgs = [p for p in sorted(root_dir.iterdir(), key=lambda x: natural_key(x.name)) if p.is_file() and p.suffix.lower() in IMAGE_EXTS]
        audios = [p for p in sorted(root_dir.iterdir(), key=lambda x: natural_key(x.name)) if p.is_file() and p.suffix.lower() in AUDIO_EXTS]
        return [(extract_name_from_txt(txt_path, root_dir.name), txt_path, imgs, audios)]

    segments: List[Tuple[str, Path, List[Path], List[Path]]] = []
    subdirs = [d for d in sorted(root_dir.iterdir(), key=lambda x: natural_key(x.name)) if d.is_dir()]
    for sub in subdirs:
        sub_txts = [p for p in sorted(sub.iterdir(), key=lambda x: natural_key(x.name)) if p.is_file() and is_canvas_txt(p)]
        if not sub_txts:
            continue
        txt_path = sub_txts[0]
        imgs = [p for p in sorted(sub.iterdir(), key=lambda x: natural_key(x.name)) if p.is_file() and p.suffix.lower() in IMAGE_EXTS]
        audios = [p for p in sorted(sub.iterdir(), key=lambda x: natural_key(x.name)) if p.is_file() and p.suffix.lower() in AUDIO_EXTS]
        base_name = extract_name_from_txt(txt_path, sub.name)
        seg_name = f"{base_name}-{sub.name}" if len(subdirs) > 1 else base_name
        segments.append((seg_name[:40], txt_path, imgs, audios))

    if not segments:
        raise RuntimeError(f"在 {root_dir} 中未找到合法的 wp.quantv.com 画布工程 .txt 文件")
    return segments


def ensure_logged_in(page: Page, profile_dir: Path) -> None:
    page.goto(DASHBOARD_URL, wait_until="domcontentloaded", timeout=30000)
    page.wait_for_timeout(1500)
    if ("/dashboard" in page.url or "/canvas" in page.url) and page.locator("text=欢迎登录").count() == 0 and page.locator("button:has-text('开始使用')").count() == 0:
        print("[OK] 已检测到有效登录态", flush=True)
        return
    login_bat = Path(__file__).resolve().parent / "login_wp_canvas.bat"
    raise RuntimeError(
        f"NEED_LOGIN: 当前尚未保存 wp.quantv.com 登录态（目录: {profile_dir}）。"
        f"请双击运行 {login_bat} 在弹出的 Edge/Chrome 窗口中登录你自己的账号并关闭该窗口后重试。"
    )


def dismiss_popups(page: Page) -> None:
    backdrop = page.locator(".compliance-announcement-backdrop")
    if backdrop.count() > 0:
        btns = backdrop.locator("button")
        if btns.count() > 0:
            try:
                btns.last.click(timeout=3000)
                page.wait_for_timeout(400)
            except Exception:
                pass
    for sel in ["button:has-text('我知道了')", "button:has-text('已阅读')", "button:has-text('同意并继续')"]:
        loc = page.locator(sel)
        if loc.count() > 0 and loc.first.is_visible():
            try:
                loc.first.click(timeout=2000)
                page.wait_for_timeout(300)
            except Exception:
                pass


def create_blank_canvas(page: Page, canvas_name: str) -> str:
    if "/dashboard" not in page.url and "/canvas" not in page.url:
        page.goto(DASHBOARD_URL, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(1500)
    elif "/canvas/editor" in page.url:
        page.goto(DASHBOARD_URL, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(1500)

    dismiss_popups(page)
    if page.locator("text=无限画布").count() > 0:
        page.locator("text=无限画布").first.click(timeout=10000)
        page.wait_for_timeout(1200)
        dismiss_popups(page)
    if page.locator("text=我的画布").count() > 0:
        page.locator("text=我的画布").first.click(timeout=10000)
        page.wait_for_timeout(1000)

    new_btn = page.locator("button:has-text('新建')").first
    new_btn.wait_for(state="visible", timeout=15000)
    new_btn.click()
    page.wait_for_timeout(500)

    dialog_input = page.locator("input[placeholder*='画布'], input[placeholder*='名称'], input[type='text']").last
    if dialog_input.count() > 0 and dialog_input.is_visible():
        dialog_input.fill(canvas_name)
        page.wait_for_timeout(200)
        confirm_btn = page.locator("button:has-text('创建'), button:has-text('确定'), button:has-text('确认'), button:has-text('新建')").last
        if confirm_btn.count() > 0 and confirm_btn.is_visible():
            confirm_btn.click()
        else:
            dialog_input.press("Enter")

    page.wait_for_url("**/canvas/editor**", timeout=20000)
    page.wait_for_timeout(1500)
    for close_sel in ["button[aria-label='Close']", "button:has-text('关闭')"]:
        c = page.locator(close_sel)
        if c.count() > 0 and c.first.is_visible():
            try:
                c.first.click(timeout=1000)
            except Exception:
                pass
    print(f"[OK] 已创建空白画布「{canvas_name}」: {page.url}", flush=True)
    print(f"CANVAS_URL_LIVE | {canvas_name} | {page.url}", flush=True)
    return page.url


def paste_merged_groups(page: Page, segments: List[Tuple[str, Path, List[Path], List[Path]]]) -> Tuple[List[str], List[str], str]:
    merged_nodes, merged_edges, target_titles, prompt_fingerprints = [], [], [], []
    detected_kind = "video"
    ts = int(time.time() * 1000)

    for group_idx, (seg_name, txt_path, imgs, audios) in enumerate(segments, start=1):
        data = json.loads(txt_path.read_text(encoding="utf-8"))
        video_model_id = next(
            (n.get("meta", {}).get("settings", {}).get("modelId", "") for n in data.get("nodes", []) if n.get("kind") == "video"),
            "",
        )
        total_refs = 1 + len(imgs) + len(audios)
        if video_model_id == "cmt6sesgp42l0u3d02qsbdist" and total_refs > 10:
            raise ValueError(f"万象 3.0 单节点参考素材上限为 10 个，第 {group_idx} 组共 {total_refs} 个，请改用 Seedance 2.5 Flash / Seedance 2.5 / happywan 或拆减素材！")
        if video_model_id in ("cmww1t5jitdhtwn2u9pq330d0", "cmsy1f45p04ueps1w2xysub04") and total_refs > 30:
            raise ValueError(f"Seedance 2.5 / 2.5 Flash 单节点参考素材上限为 30 个，第 {group_idx} 组共 {total_refs} 个，请改用 happywan 或拆减素材！")
        if video_model_id == "cmxfp31j90omzurwqjkh7y2ac" and total_refs > 70:
            raise ValueError(f"happywan 单节点参考素材上限为 70 个，第 {group_idx} 组共 {total_refs} 个，请拆减素材！")

        x_offset = (group_idx - 1) * 1300
        id_map, group_target_title, group_prompt_fp = {}, "", ""
        raw_nodes = data.get("nodes", [])
        min_x = min((n.get("x") or 0) for n in raw_nodes) if raw_nodes else 0
        min_y = min((n.get("y") or 0) for n in raw_nodes) if raw_nodes else 0

        for i, node in enumerate(raw_nodes):
            old_id = node.get("id", f"n-{i}")
            new_id = f"node-{ts}-{group_idx}-{i}"
            id_map[old_id] = new_id
            node["id"] = new_id
            node["x"] = (node.get("x") or 0) - min_x + x_offset
            node["y"] = (node.get("y") or 0) - min_y
            if node.get("kind") == "text" and not group_prompt_fp:
                raw_txt = str((node.get("meta") or {}).get("content") or (node.get("meta") or {}).get("text") or node.get("content") or "")
                compact_txt = re.sub(r"\s+", " ", raw_txt).strip()
                group_prompt_fp = compact_txt[:40]
            if node.get("kind") in ("video", "image"):
                detected_kind = node.get("kind")
                base_title = str(node.get("title") or "生成节点").strip()
                if len(segments) > 1 and f"第{group_idx}" not in base_title:
                    base_title = f"[第{group_idx}组] {base_title}"
                    node["title"] = base_title
                group_target_title = base_title
            merged_nodes.append(node)

        for i, edge in enumerate(data.get("edges", [])):
            edge["id"] = f"edge-{ts}-{group_idx}-{i}"
            if edge.get("from") in id_map:
                edge["from"] = id_map[edge["from"]]
            if edge.get("to") in id_map:
                edge["to"] = id_map[edge["to"]]
            merged_edges.append(edge)

        target_titles.append(group_target_title)
        prompt_fingerprints.append(group_prompt_fp)

    prepared_json = json.dumps(
        {"__canvas": "da-ai-canvas", "version": 2, "nodes": merged_nodes, "edges": merged_edges, "stickers": []},
        ensure_ascii=False,
    )
    expected_nodes = len(merged_nodes)

    page.evaluate(
        """(text) => {
            const dt = new DataTransfer();
            dt.setData('text/plain', text);
            const ev = new ClipboardEvent('paste', { clipboardData: dt, bubbles: true, cancelable: true });
            document.dispatchEvent(ev);
            window.dispatchEvent(ev);
        }""",
        prepared_json,
    )
    page.wait_for_timeout(1500)
    if page.locator("article").count() < expected_nodes:
        page.evaluate("async (text) => { await navigator.clipboard.writeText(text); }", prepared_json)
        vp = page.viewport_size or {"width": 1440, "height": 900}
        page.mouse.click(vp["width"] * 0.5, vp["height"] * 0.45)
        page.wait_for_timeout(200)
        page.keyboard.press("Control+v")
        page.wait_for_timeout(1500)

    page.wait_for_function("(n) => document.querySelectorAll('article').length >= n", arg=expected_nodes, timeout=15000)
    print(f"[OK] 已一次性横向铺开粘贴 {len(segments)} 组工程（类型: {detected_kind}，节点数: {page.locator('article').count()}）", flush=True)
    return target_titles, prompt_fingerprints, detected_kind


def _extract_task_id_from_obj(obj, exclude_ids: set) -> str:
    """从提交生成接口返回的 JSON 中提取服务端唯一任务 ID（如 cmxu0...）。"""
    if not isinstance(obj, dict):
        return ""
    for key in ("taskId", "task_id", "id"):
        val = obj.get(key)
        if isinstance(val, str) and len(val) >= 12 and val not in exclude_ids and not val.startswith("http"):
            return val
    for sub_key in ("task", "item", "data", "result"):
        sub = obj.get(sub_key)
        if isinstance(sub, dict):
            tid = _extract_task_id_from_obj(sub, exclude_ids)
            if tid:
                return tid
    return ""


def assemble_and_optionally_submit(
    page: Page,
    image_paths: List[Path],
    audio_paths: List[Path],
    target_title: str,
    auto_generate: bool,
    canvas_id: str = "",
    known_task_ids: Optional[set] = None,
) -> Tuple[str, float]:
    target_node = None
    if target_title:
        loc = page.locator("article", has_text=target_title)
        if loc.count() > 0:
            target_node = loc.last
    if target_node is None:
        for kw in ("视频节点", "改图节点", "双击生成"):
            loc = page.locator("article", has_text=kw)
            if loc.count() > 0:
                target_node = loc.last
                break
    if target_node is None:
        raise RuntimeError(f"未找到目标生成节点: {target_title}")

    try:
        target_node.scroll_into_view_if_needed(timeout=5000)
    except Exception:
        pass
    target_node.click(force=True)
    page.wait_for_timeout(800)

    all_media = list(image_paths) + list(audio_paths)
    if all_media:
        multi_input = page.locator("input[type='file'][multiple]")
        if multi_input.count() > 0:
            multi_input.last.set_input_files([str(p) for p in all_media])
        else:
            add_btn = page.locator("button[title*='上传参考素材'], button:has-text('上传参考素材'), button:not([disabled]):has-text('添加')").last
            add_btn.wait_for(state="visible", timeout=10000)
            with page.expect_file_chooser(timeout=15000) as fc_info:
                add_btn.click()
            fc_info.value.set_files([str(p) for p in all_media])
        if image_paths:
            page.get_by_text(f"图片{len(image_paths)}", exact=True).last.wait_for(state="visible", timeout=90000)
        if audio_paths:
            page.get_by_text(f"音频{len(audio_paths)}", exact=True).last.wait_for(state="visible", timeout=90000)
        page.wait_for_timeout(1000)

    ref_labels = ["文本1"] + [f"图片{i}" for i in range(1, len(image_paths) + 1)] + [f"音频{i}" for i in range(1, len(audio_paths) + 1)]
    for label in ref_labels:
        chip = page.get_by_text(label, exact=True).last
        chip.wait_for(state="visible", timeout=10000)
        chip.click()
        page.wait_for_timeout(200)
    print(f"[OK] 已引用素材: {', '.join('@' + x for x in ref_labels)}", flush=True)

    try:
        page.locator("text=已保存").first.wait_for(state="visible", timeout=20000)
    except PwTimeoutError:
        page.wait_for_timeout(1500)

    captured_task_id = ""
    submit_ts = time.time()

    if auto_generate:
        submit_btn = page.locator("button.drawer-submit").last
        submit_btn.wait_for(state="visible", timeout=10000)
        btn_title = submit_btn.get_attribute("title") or ""
        if "积分余额不足" in btn_title or submit_btn.is_disabled():
            credits = ""
            try:
                credits = page.locator(".editor-credits").first.inner_text().strip()
            except Exception:
                pass
            raise RuntimeError(f"CREDITS_INSUFFICIENT: 当前积分余额不足（{credits}），无法生成「{target_title}」，画布已保存: {page.url}")

        # 监听本次提交触发的 /models-api/ POST 响应，精准捕获服务端返回的 taskId
        exclude = set(known_task_ids or set())
        if canvas_id:
            exclude.add(canvas_id)
        found_ids: List[str] = []

        def on_submit_resp(resp):
            try:
                req = resp.request
                if req.method != "POST" or "/models-api/" not in resp.url:
                    return
                if "/canvas/documents" in resp.url or "/upload" in resp.url or "/assets" in resp.url:
                    return
                if resp.status not in (200, 201):
                    return
                if "json" not in (resp.headers.get("content-type") or ""):
                    return
                body = resp.json()
                tid = _extract_task_id_from_obj(body, exclude)
                if tid and tid not in found_ids:
                    found_ids.append(tid)
            except Exception:
                pass

        page.on("response", on_submit_resp)
        try:
            submit_ts = time.time()
            submit_btn.click()
            page.wait_for_timeout(1200)

            # 兼容网站新增的积分消耗二次确认弹窗（「确认提交」）
            confirm_btn = page.get_by_role("button", name="确认提交")
            if confirm_btn.count() > 0 and confirm_btn.first.is_visible():
                submit_ts = time.time()
                confirm_btn.first.click()
                page.wait_for_timeout(1800)
                print(f"[OK] 已自动点击「确认提交」弹窗: {target_title}", flush=True)
            else:
                page.wait_for_timeout(600)
        finally:
            try:
                page.remove_listener("response", on_submit_resp)
            except Exception:
                pass

        if found_ids:
            captured_task_id = found_ids[-1]
            if known_task_ids is not None:
                known_task_ids.add(captured_task_id)
            print(f"[OK] 已自动提交生成任务（{btn_title or '生成'}）: {target_title} | taskId={captured_task_id}", flush=True)
        else:
            print(f"[OK] 已自动提交生成任务（{btn_title or '生成'}）: {target_title}", flush=True)

    page.keyboard.press("Escape")
    page.wait_for_timeout(400)
    return captured_task_id, submit_ts


def extract_media_urls_from_tasks(tasks_json) -> List[Tuple[str, str, str]]:
    items = tasks_json if isinstance(tasks_json, list) else (tasks_json.get("items") or tasks_json.get("data") or [])
    out = []
    for t in items:
        if not isinstance(t, dict):
            continue
        tid = str(t.get("id") or "")
        status = str(t.get("status") or t.get("state") or "").lower()
        url = ""
        for key in ("resultUrl", "mediaUrl", "outputUrl", "videoUrl", "imageUrl", "url"):
            if t.get(key) and isinstance(t.get(key), str) and t[key].startswith("http"):
                url = t[key]
                break
        if not url:
            res = t.get("result") or t.get("output") or t.get("outputs")
            if isinstance(res, dict):
                for key in ("url", "mediaUrl", "videoUrl", "imageUrl", "resultUrl"):
                    if res.get(key) and isinstance(res.get(key), str) and res[key].startswith("http"):
                        url = res[key]
                        break
                if not url and isinstance(res.get("urls"), list) and res["urls"]:
                    url = str(res["urls"][0])
            elif isinstance(res, list) and res:
                first = res[0]
                if isinstance(first, str) and first.startswith("http"):
                    url = first
                elif isinstance(first, dict):
                    url = str(first.get("url") or first.get("mediaUrl") or "")
        out.append((tid, status, url))
    return out


def _extract_gen_urls_from_obj(obj, detected_kind: str) -> List[str]:
    """递归扫描任意 JSON 响应，提取包含 /gen_ 的成品 CDN 直链。"""
    found: List[str] = []
    exts = (".mp4", ".mov", ".webm") if detected_kind == "video" else (".png", ".jpg", ".jpeg", ".webp")

    def walk(x):
        if isinstance(x, str):
            if x.startswith("http") and "cdn.quantv.com" in x and "/gen_" in x:
                base = x.split("?")[0].lower()
                if any(base.endswith(e) for e in exts):
                    found.append(x.split("?")[0] if detected_kind == "image" else x)
        elif isinstance(x, dict):
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    walk(obj)
    return found


def _parse_item_timestamp(val) -> Optional[float]:
    """解析任务项的 createdAt（支持 ISO8601 字符串或秒/毫秒时间戳）。"""
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val) / 1000.0 if val > 1e12 else float(val)
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except Exception:
            return None
    return None


def _extract_item_media_url(item: dict, detected_kind: str) -> str:
    """仅从单条已命中的任务 item 自身提取成品 CDN 直链（优先含 /gen_）。"""
    gen_urls = _extract_gen_urls_from_obj(item, detected_kind)
    if gen_urls:
        return gen_urls[0]
    for key in ("resultUrl", "mediaUrl", "outputUrl", "videoUrl", "imageUrl", "url"):
        val = item.get(key)
        if isinstance(val, str) and val.startswith("http") and "/gen_" in val:
            return val.split("?")[0] if detected_kind == "image" else val
    res = item.get("result") or item.get("output") or item.get("outputs")
    if isinstance(res, dict):
        for key in ("url", "mediaUrl", "videoUrl", "imageUrl", "resultUrl"):
            val = res.get(key)
            if isinstance(val, str) and val.startswith("http") and "/gen_" in val:
                return val.split("?")[0] if detected_kind == "image" else val
        if isinstance(res.get("urls"), list):
            for u in res["urls"]:
                if isinstance(u, str) and u.startswith("http") and "/gen_" in u:
                    return u.split("?")[0] if detected_kind == "image" else u
    elif isinstance(res, list):
        for elem in res:
            if isinstance(elem, str) and elem.startswith("http") and "/gen_" in elem:
                return elem.split("?")[0] if detected_kind == "image" else elem
            if isinstance(elem, dict):
                for key in ("url", "mediaUrl", "videoUrl", "imageUrl", "resultUrl"):
                    val = elem.get(key)
                    if isinstance(val, str) and val.startswith("http") and "/gen_" in val:
                        return val.split("?")[0] if detected_kind == "image" else val
    return ""


def wait_and_download_results(
    page: Page,
    canvas_url: str,
    target_titles: List[str],
    detected_kind: str,
    download_dir: Path,
    timeout_sec: int,
    auth_headers: dict,
    intercepted_urls: List[str],
    node_task_map: Optional[Dict[int, str]] = None,
    submit_timestamps: Optional[Dict[int, float]] = None,
    prompt_fingerprints: Optional[List[str]] = None,
) -> List[Path]:
    """
    主辅双保险精准完成检测（彻底根治画布快照回写延迟 + 100% 防抓重防抓串）：
      - 主通道（我的作品 / 任务接口）：GET /models-api/gen/tasks?mediaType=<video|image>&includeStats=true
        优先级 A：item.id == node_task_map[idx]（提交时精准绑定的 taskId）
        优先级 B：未抓到 taskId 时，校验 item.createdAt >= submit_ts - 5s 且命中该节点唯一 title 或提示词前 40 字指纹
      - 辅通道（画布 graph.nodes + 节点自身 article DOM + 实时下载按钮 + 单组响应拦截）：
        按节点唯一 title 精确匹配，与主通道互为保险；严禁跨节点共用 URL。
    """
    canvas_id = urllib.parse.parse_qs(urllib.parse.urlparse(canvas_url).query).get("id", [""])[0]
    if not canvas_id:
        raise RuntimeError(f"无法从画布链接解析 canvas_id: {canvas_url}")

    total = len(target_titles)
    download_dir.mkdir(parents=True, exist_ok=True)
    default_ext = ".mp4" if detected_kind == "video" else ".png"
    downloaded_map: Dict[int, Path] = {}
    used_urls = set()
    task_map: Dict[int, str] = dict(node_task_map or {})
    claimed_task_ids = set(v for v in task_map.values() if v)
    sub_ts_map: Dict[int, float] = dict(submit_timestamps or {})
    fp_list: List[str] = list(prompt_fingerprints or [""] * total)

    def download_from_url(idx: int, url: str, via: str) -> bool:
        clean_url = url.split("?")[0] if detected_kind == "image" else url
        if not clean_url or clean_url in used_urls:
            return False
        ext = Path(urllib.parse.urlparse(clean_url).path).suffix.lower() or default_ext
        out_file = download_dir / f"{idx:02d}_gen_{detected_kind}{ext}"
        try:
            req = urllib.request.Request(clean_url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=180) as resp, open(out_file, "wb") as f:
                f.write(resp.read())
            if out_file.exists() and out_file.stat().st_size > 1024:
                downloaded_map[idx] = out_file
                used_urls.add(clean_url)
                print(
                    f"DOWNLOAD_READY | {len(downloaded_map)}/{total} (第{idx}组 · {via}) | {out_file} ({out_file.stat().st_size} bytes)",
                    flush=True,
                )
                return True
        except Exception as e:
            print(f"[WARN] 第 {idx} 组通过 {via} 下载异常: {e}", flush=True)
        return False

    # 图片：提交 30 秒后每 3 秒检查一次；视频：提交 60 秒（1 分钟）后每 10 秒检查一次（上限 15 分钟）
    if detected_kind == "video":
        initial_wait = min(60, max(10, timeout_sec // 5))
        poll_interval_sec = 10
    else:
        initial_wait = min(30, max(5, timeout_sec // 4))
        poll_interval_sec = 3

    print(
        f"[INFO] 全部 {total} 组{detected_kind}任务已提交，等待 {initial_wait} 秒后开启「我的作品任务接口 + 画布双保险」每 {poll_interval_sec} 秒检查一次（最长等待 {timeout_sec // 60} 分钟）...",
        flush=True,
    )
    page.wait_for_timeout(initial_wait * 1000)

    deadline, last_log = time.time() + max(30, timeout_sec - initial_wait), 0.0

    while time.time() < deadline and len(downloaded_map) < total:
        # --- 主通道：读取「我的作品 / 任务列表」全状态接口 ---
        task_items = []
        try:
            tasks_json = page.evaluate(
                """async ({mediaType, headers}) => {
                    try {
                        const r = await fetch(`/models-api/gen/tasks?mediaType=${mediaType}&includeStats=true`, { headers });
                        if (r.ok) return await r.json();
                    } catch(e) {}
                    return null;
                }""",
                {"mediaType": detected_kind, "headers": auth_headers or {}},
            )
            if isinstance(tasks_json, list):
                task_items = [x for x in tasks_json if isinstance(x, dict)]
            elif isinstance(tasks_json, dict):
                raw_items = tasks_json.get("items") or tasks_json.get("data") or []
                if isinstance(raw_items, list):
                    task_items = [x for x in raw_items if isinstance(x, dict)]
        except Exception:
            task_items = []

        # --- 辅通道：读取画布文档 graph.nodes ---
        nodes = []
        try:
            doc_json = page.evaluate(
                """async ({cid, headers}) => {
                    try {
                        const r = await fetch(`/models-api/canvas/documents/${cid}`, { headers });
                        if (r.ok) return await r.json();
                    } catch(e) {}
                    return null;
                }""",
                {"cid": canvas_id, "headers": auth_headers or {}},
            )
            if isinstance(doc_json, dict):
                g = doc_json.get("graph") or {}
                if isinstance(g, str):
                    g = json.loads(g)
                nodes = g.get("nodes") or []
        except Exception:
            nodes = []

        progress_notes = []
        for idx, title in enumerate(target_titles, start=1):
            if idx in downloaded_map:
                continue

            # 0) 主通道：按 taskId（优先级 A）或 时间戳 + 唯一标题/提示词指纹（优先级 B）精准匹配任务接口
            matched_task = None
            bound_tid = task_map.get(idx, "")
            if bound_tid:
                for it in task_items:
                    if str(it.get("id") or "") == bound_tid:
                        matched_task = it
                        break
            else:
                fp = (fp_list[idx - 1] if idx - 1 < len(fp_list) else "").strip()
                fp_compact = re.sub(r"\s+", "", fp)
                sub_ts = sub_ts_map.get(idx, 0.0)
                for it in task_items:
                    it_id = str(it.get("id") or "")
                    if not it_id or it_id in claimed_task_ids:
                        continue
                    it_ts = _parse_item_timestamp(it.get("createdAt") or it.get("created_at"))
                    if sub_ts > 0 and it_ts is not None and it_ts < (sub_ts - 5.0):
                        continue
                    blob = json.dumps(it, ensure_ascii=False)
                    blob_compact = re.sub(r"\s+", "", blob)
                    title_hit = bool(title.strip()) and (title.strip() in blob)
                    fp_hit = len(fp_compact) >= 12 and (fp_compact in blob_compact)
                    if title_hit or fp_hit:
                        matched_task = it
                        task_map[idx] = it_id
                        claimed_task_ids.add(it_id)
                        print(f"[OK] 任务接口二次指纹绑定: 第{idx}组 ({title}) -> taskId={it_id}", flush=True)
                        break

            if matched_task is not None:
                t_id = str(matched_task.get("id") or "")
                t_status = str(matched_task.get("status") or matched_task.get("state") or "").lower()
                if any(f in t_status for f in ("fail", "error", "cancel")):
                    err_detail = str(matched_task.get("error") or matched_task.get("errorMessage") or matched_task.get("message") or t_status)
                    raise RuntimeError(
                        f"TASK_FAILED: 第 {idx} 组（{title}）生成失败（taskId={t_id}, status={t_status}, reason={err_detail}），请查看画布: {canvas_url}"
                    )
                if t_status in ("completed", "success", "succeeded", "done"):
                    item_url = _extract_item_media_url(matched_task, detected_kind)
                    if item_url and download_from_url(idx, item_url, f"我的作品任务接口/{t_id[:10]}"):
                        continue
                else:
                    progress_notes.append(f"第{idx}组:任务接口({t_status or 'processing'})")

            # 1) 辅通道 B（graph.nodes，按唯一 title 精确匹配）
            matched = None
            for n in nodes:
                if n.get("kind") == detected_kind and (
                    str(n.get("title") or "").strip() == title.strip()
                    or title.strip() in str(n.get("title") or "")
                ):
                    matched = n
                    break

            if matched is not None:
                meta = matched.get("meta") or {}
                gen_status = str(meta.get("generationStatus") or meta.get("status") or "").lower()
                media_status = str(meta.get("mediaStatus") or "").lower()
                prog = meta.get("mediaProgress")
                raw_url = str(meta.get("originalMediaUrl") or meta.get("mediaUrl") or "")

                if any(f in gen_status for f in ("fail", "error", "cancel")) or any(f in media_status for f in ("fail", "error")):
                    raise RuntimeError(f"TASK_FAILED: 第 {idx} 组（{title}）生成失败（status={gen_status}/{media_status}），请查看画布: {canvas_url}")

                if (
                    (gen_status in ("completed", "success", "succeeded", "done") or media_status == "ready")
                    and raw_url.startswith("http")
                    and "/gen_" in raw_url
                ):
                    if download_from_url(idx, raw_url, "graph.nodes"):
                        continue
                elif matched_task is None:
                    pct = f" {prog}%" if prog is not None else ""
                    progress_notes.append(f"第{idx}组:{gen_status or 'running'}{pct}")

            # 2) 辅通道 A（单组任务时，实时响应拦截到的 /gen_ 成品直链；多组严禁盲抓防串）
            fresh_intercepted = [u for u in intercepted_urls if (u.split("?")[0] if detected_kind == "image" else u) not in used_urls]
            if fresh_intercepted and total == 1:
                if download_from_url(idx, fresh_intercepted[-1], "实时响应拦截"):
                    continue

            # 3) 辅通道 C（节点自身 article DOM + 顶部「下载」按钮，按唯一 title 精确匹配）
            node_loc = page.locator("article").filter(has_text=title).last
            if node_loc.count() > 0:
                try:
                    dom_url = node_loc.evaluate(
                        """(el, kind) => {
                            const sel = kind === 'video' ? 'video source, video' : 'img';
                            const list = Array.from(el.querySelectorAll(sel))
                                .map(x => x.getAttribute('src') || x.currentSrc || '')
                                .filter(s => s.startsWith('http') && s.includes('cdn.quantv.com') && s.includes('/gen_'));
                            return list.length ? list[list.length - 1] : '';
                        }""",
                        detected_kind,
                    )
                    if dom_url and download_from_url(idx, dom_url, "页面DOM直链"):
                        continue
                except Exception:
                    pass

                try:
                    node_loc.scroll_into_view_if_needed(timeout=2000)
                    node_loc.click(force=True, timeout=3000)
                    page.wait_for_timeout(450)
                    dl_btn = page.get_by_role("button", name="下载").first
                    if dl_btn.count() > 0 and dl_btn.is_visible() and (not dl_btn.is_disabled()):
                        with page.expect_download(timeout=120000) as dl_info:
                            dl_btn.click()
                        dl = dl_info.value
                        ext = Path(dl.suggested_filename).suffix.lower() or default_ext
                        out_file = download_dir / f"{idx:02d}_gen_{detected_kind}{ext}"
                        dl.save_as(str(out_file))
                        if out_file.exists() and out_file.stat().st_size > 1024:
                            downloaded_map[idx] = out_file
                            print(
                                f"DOWNLOAD_READY | {len(downloaded_map)}/{total} (第{idx}组 · 实时下载按钮) | {out_file} ({out_file.stat().st_size} bytes)",
                                flush=True,
                            )
                    page.keyboard.press("Escape")
                    page.wait_for_timeout(200)
                except Exception:
                    try:
                        page.keyboard.press("Escape")
                    except Exception:
                        pass

        if len(downloaded_map) >= total:
            break

        if time.time() - last_log >= 20:
            print(f"[WAIT] 已下载 {len(downloaded_map)}/{total} | {' / '.join(progress_notes) or '渲染中'}", flush=True)
            last_log = time.time()
        page.wait_for_timeout(poll_interval_sec * 1000)

    if len(downloaded_map) < total:
        raise TimeoutError(
            f"GENERATION_TIMEOUT: 等待生成超时（{timeout_sec}s），当前完成 {len(downloaded_map)}/{total}，画布链接: {canvas_url}"
        )

    print(f"[OK] 全部 {total} 个生成任务已按顺序无损下载完成！", flush=True)
    return [downloaded_map[i] for i in range(1, total + 1)]


def clone_profile_for_run(master_profile: Path) -> Tuple[Path, Optional[Path]]:
    """
    为本次进程克隆一份轻量独立登录态分身目录（只复制核心 Cookie / Local Storage / Local State，
    跳过大体积缓存与文件锁），支持 5-6 个对话同时并发打开画布、共享已登录状态且完全不抢文件锁。
    返回 (实际使用的 profile_dir, 需在结束时清理的 temp_dir 或 None)。
    """
    if not master_profile.exists() or not (master_profile / "Default").exists():
        return master_profile, None

    tmp_dir = Path(tempfile.mkdtemp(prefix=f"wp_prof_{os.getpid()}_"))
    lock_names = {"SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile", "LOCK", "LOCK.tmp"}
    skip_dirs = {
        "Cache", "Code Cache", "GPUCache", "GrShaderCache", "GraphiteDawnCache",
        "ShaderCache", "Crashpad", "BrowserMetrics", "Service Worker", "OptimizationGuidePredictionModels",
    }

    def copy_safe(src_item: Path, dst_item: Path):
        if src_item.name in lock_names:
            return
        try:
            if src_item.is_dir():
                if src_item.name in skip_dirs:
                    return
                dst_item.mkdir(parents=True, exist_ok=True)
                for child in src_item.iterdir():
                    copy_safe(child, dst_item / child.name)
            elif src_item.is_file():
                dst_item.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_item, dst_item)
        except Exception:
            # 忽略极个别正在被其他进程占用的非核心文件
            pass

    # 复制根目录关键状态文件（Local State 含 Windows DPAPI 密钥，确保 Cookie 可正常解密）
    for root_name in ("Local State", "First Run"):
        f = master_profile / root_name
        if f.is_file():
            copy_safe(f, tmp_dir / root_name)

    # 复制 Default 下核心登录与存储目录
    src_def = master_profile / "Default"
    dst_def = tmp_dir / "Default"
    dst_def.mkdir(parents=True, exist_ok=True)
    for item_name in ("Network", "Local Storage", "Session Storage", "IndexedDB", "Preferences", "Secure Preferences", "Web Data"):
        item = src_def / item_name
        if item.exists():
            copy_safe(item, dst_def / item_name)

    return tmp_dir, tmp_dir


def launch_browser_context(p, profile_dir: Path, headless: bool = True):
    profile_dir.mkdir(parents=True, exist_ok=True)
    for channel in ["msedge", "chrome", None]:
        try:
            kwargs = dict(
                user_data_dir=str(profile_dir),
                headless=headless,
                accept_downloads=True,
                viewport={"width": 1440, "height": 900},
                permissions=["clipboard-read", "clipboard-write"],
                args=["--disable-blink-features=AutomationControlled"],
            )
            if channel:
                kwargs["channel"] = channel
            ctx = p.chromium.launch_persistent_context(**kwargs)
            print(f"[OK] 已启动本机浏览器 ({channel or 'chromium'} · {'后台极速' if headless else '有界面'})", flush=True)
            return ctx
        except Exception:
            continue
    raise RuntimeError("未能启动本机 Edge / Chrome / Chromium 浏览器")


def main():
    parser = argparse.ArgumentParser(description="auto-video-remake 全自动无限画布引擎")
    parser.add_argument("target_dir", nargs="?", help="交付文件夹或改图目录路径")
    parser.add_argument("--make-grid", nargs="+", help="将 2–4 张图片拼成 1×2 / 2×2 拼图")
    parser.add_argument("--out", help="配合 --make-grid 使用的输出图片路径")
    parser.add_argument("--auto-generate", action="store_true", help="装配后自动并发点击生成")
    parser.add_argument("--download-dir", help="生成完成后自动下载成品的目标目录")
    parser.add_argument("--split-grid", choices=["2x2", "1x2"], help="下载拼图改图结果后自动裁切回独立单图")
    parser.add_argument("--max-cells", type=int, default=4, help="配合 --split-grid 的有效格数（默认4）")
    parser.add_argument("--concat-out", help="多段视频下载完成后自动无损拼接为完整成片路径")
    parser.add_argument("--timeout", type=int, default=0, help="轮询超时秒数（默认图片240s，视频900s即15分钟）")
    parser.add_argument("--open", action="store_true", help="完成后在系统默认浏览器打开画布")
    parser.add_argument("--headed", action="store_true", help="有界面调试模式")
    args = parser.parse_args()

    if args.make_grid:
        if not args.out:
            raise ValueError("使用 --make-grid 必须提供 --out 输出路径")
        make_grid_image([Path(p).resolve() for p in args.make_grid], Path(args.out).resolve())
        return

    if not args.target_dir:
        parser.print_help()
        sys.exit(1)

    master_profile = resolve_profile_dir()
    run_profile, temp_profile_to_clean = clone_profile_for_run(master_profile)
    if temp_profile_to_clean:
        print(f"[OK] 已创建多开隔离登录分身（母盘: {master_profile}）", flush=True)

    target_dir = Path(args.target_dir).resolve()
    segments = collect_segments(target_dir)
    print(f"[INFO] 共识别到 {len(segments)} 组画布任务: {[s[0] for s in segments]}", flush=True)

    main_canvas_name = segments[0][0] if len(segments) == 1 else re.sub(r"^\d+视频反推-", "", target_dir.name)
    if len(segments) > 1:
        main_canvas_name = f"{main_canvas_name}（共{len(segments)}组）"[:40]

    downloaded_files: List[Path] = []
    auth_headers: dict = {}
    intercepted_urls: List[str] = []
    active_kind = ["video"]
    try:
        with sync_playwright() as p:
            ctx = launch_browser_context(p, run_profile, headless=not args.headed)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()

            # 自动捕获页面自身发往 /models-api/ 的鉴权请求头
            def capture_auth(req):
                if "/models-api/" in req.url and "authorization" in req.headers:
                    auth_headers["authorization"] = req.headers["authorization"]

            # 通道 A：实时拦截页面收到的 /models-api/ JSON 响应，第一时间捕获 /gen_ 成品直链
            def capture_gen_response(resp):
                try:
                    if "/models-api/" in resp.url and resp.status == 200 and "json" in (resp.headers.get("content-type") or ""):
                        body = resp.json()
                        for u in _extract_gen_urls_from_obj(body, active_kind[0]):
                            if u not in intercepted_urls:
                                intercepted_urls.append(u)
                except Exception:
                    pass

            page.on("request", capture_auth)
            page.on("response", capture_gen_response)

            ensure_logged_in(page, master_profile)
            canvas_url = create_blank_canvas(page, main_canvas_name)
            canvas_id = urllib.parse.parse_qs(urllib.parse.urlparse(canvas_url).query).get("id", [""])[0]
            target_titles, prompt_fingerprints, detected_kind = paste_merged_groups(page, segments)
            active_kind[0] = detected_kind
            intercepted_urls.clear()

            node_task_map: Dict[int, str] = {}
            submit_timestamps: Dict[int, float] = {}
            known_task_ids = set()

            for idx, ((seg_name, txt_path, imgs, audios), target_title) in enumerate(zip(segments, target_titles), start=1):
                print(f"\n--- [{idx}/{len(segments)}] 装配第 {idx} 组: {seg_name} ({len(imgs)}图, {len(audios)}音) ---", flush=True)
                tid, sub_ts = assemble_and_optionally_submit(
                    page,
                    imgs,
                    audios,
                    target_title,
                    auto_generate=args.auto_generate,
                    canvas_id=canvas_id,
                    known_task_ids=known_task_ids,
                )
                if tid:
                    node_task_map[idx] = tid
                submit_timestamps[idx] = sub_ts

            print(f"\nCANVAS_READY | {main_canvas_name} | {len(segments)}组 | {canvas_url}", flush=True)

            if args.auto_generate and args.download_dir:
                timeout_sec = args.timeout or (240 if detected_kind == "image" else 900)
                downloaded_files = wait_and_download_results(
                    page,
                    canvas_url=canvas_url,
                    target_titles=target_titles,
                    detected_kind=detected_kind,
                    download_dir=Path(args.download_dir).resolve(),
                    timeout_sec=timeout_sec,
                    auth_headers=auth_headers,
                    intercepted_urls=intercepted_urls,
                    node_task_map=node_task_map,
                    submit_timestamps=submit_timestamps,
                    prompt_fingerprints=prompt_fingerprints,
                )

            ctx.close()
    finally:
        if temp_profile_to_clean and temp_profile_to_clean.exists():
            shutil.rmtree(temp_profile_to_clean, ignore_errors=True)

    if downloaded_files and args.split_grid:
        split_dir = Path(args.download_dir).resolve() / "单图拆分"
        for f in downloaded_files:
            for c in split_grid_image(f, split_dir, layout=args.split_grid, max_cells=args.max_cells):
                print(f"SPLIT_CELL_READY | {c}", flush=True)

    if downloaded_files and args.concat_out:
        concat_videos(downloaded_files, Path(args.concat_out).resolve())

    if args.open:
        try:
            os.startfile(canvas_url)
        except Exception:
            webbrowser.open(canvas_url)
        print(f"[OK] 已在默认浏览器打开画布: {canvas_url}", flush=True)


if __name__ == "__main__":
    main()
