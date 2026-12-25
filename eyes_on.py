#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""eyes-on：让人类帮 AI 看一眼图片 / 视频的命令行弹窗选择工具。

传入一张图片或一个视频，弹窗展示内容，下方列出命令行传入的选项并提供自定义输入框；
人类点选选项或回车提交后，所选文本以一行纯文本输出到 stdout。

用法:
    eyes-on <文件路径> [-o 选项]...
    python eyes_on.py <文件路径> [-o 选项]...

示例:
    eyes-on photo.jpg -o 保留 -o 删除 -o 稍后处理
    eyes-on clip.mp4 -o 标签A -o 标签B

输出:
    点选某个选项按钮，或输入框回车提交自定义内容 -> stdout 输出该文本（一行），退出码 0
    直接关闭窗口 / 按 Esc（相当于选择「未选择」） -> stdout 输出「未选择」，退出码 0
    参数错误 / 文件不存在 / 不支持的文件 / 依赖缺失  -> stderr 报错，退出码 2

运行环境:
    需要带 tkinter 与 Pillow 的 Python 3.9+；播放视频还需要 PATH 中有 ffmpeg 与 ffprobe。
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
from collections import namedtuple

EXIT_OK = 0
EXIT_ERROR = 2
CANCELLED_TEXT = "未选择"

VIDEO_EXTS = {
    ".mp4", ".m4v", ".mov", ".mkv", ".avi", ".webm", ".wmv", ".flv",
    ".mpg", ".mpeg", ".ts", ".mts", ".m2ts", ".3gp", ".ogv",
}
IMAGE_EXTS = {
    ".png", ".jpg", ".jpeg", ".jfif", ".bmp", ".gif", ".webp", ".tif",
    ".tiff", ".ico", ".ppm", ".pgm", ".pbm", ".tga",
}

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

VideoInfo = namedtuple("VideoInfo", "width height fps duration")


class ToolError(Exception):
    """可直接展示给用户的错误。"""


# --------------------------------------------------------------------------
# 工具函数
# --------------------------------------------------------------------------

def fmt_time(t):
    seconds = max(0, int(t))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def fit_size(w, h, max_w, max_h):
    """等比缩小到 max_w x max_h 之内，不放大。"""
    scale = min(max_w / float(w), max_h / float(h), 1.0)
    return max(1, int(round(w * scale))), max(1, int(round(h * scale)))


def _parse_rate(text):
    if not text:
        return 0.0
    text = str(text).strip()
    try:
        if "/" in text:
            num, den = text.split("/", 1)
            den_f = float(den)
            return float(num) / den_f if den_f else 0.0
        return float(text)
    except (ValueError, ZeroDivisionError):
        return 0.0


def _parse_float(text, default=0.0):
    try:
        value = float(text)
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


# --------------------------------------------------------------------------
# 输入解析
# --------------------------------------------------------------------------

def check_dependencies():
    missing = []
    try:
        import tkinter  # noqa: F401
    except Exception:
        missing.append("tkinter")
    try:
        from PIL import Image, ImageTk  # noqa: F401
    except Exception:
        missing.append("Pillow")
    if missing:
        sys.stderr.write(
            "错误：当前 Python 缺少依赖：%s\n"
            "  当前解释器：%s\n"
            "  请改用同时具备 tkinter 和 Pillow 的 Python 3 运行 eyes-on\n"
            % ("、".join(missing), sys.executable)
        )
        return False
    return True


def find_program(name):
    found = shutil.which(name)
    if not found:
        raise ToolError(f"未找到 {name}（播放视频需要 ffmpeg 与 ffprobe 在 PATH 中）")
    return found


def resolve_input(arg):
    """校验文件并判断类型，图片返回已解码的 PIL Image。"""
    path = os.path.abspath(os.path.expanduser(arg))
    if not os.path.exists(path):
        raise ToolError(f"文件不存在：{arg}")
    if os.path.isdir(path):
        raise ToolError(f"路径是目录，不是文件：{arg}")
    ext = os.path.splitext(path)[1].lower()
    if ext in VIDEO_EXTS:
        return path, "video", None
    from PIL import Image

    try:
        im = Image.open(path)
        im.load()
    except Exception as exc:  # 图片损坏、伪装扩展名等
        if ext in IMAGE_EXTS:
            raise ToolError(f"无法解码图片：{arg}（{exc}）")
        raise ToolError(f"不支持的文件类型（仅支持图片和视频）：{arg}")
    return path, "image", im


def probe_video(path, ffprobe):
    cmd = [
        ffprobe, "-v", "error", "-select_streams", "v:0",
        "-show_entries",
        "stream=width,height,avg_frame_rate,r_frame_rate,duration"
        ":stream_tags=rotate:stream_side_data=rotation"
        ":format=duration",
        "-of", "json", path,
    ]
    try:
        res = subprocess.run(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=60, creationflags=CREATE_NO_WINDOW,
        )
    except Exception as exc:
        raise ToolError(f"调用 ffprobe 失败：{exc}")
    if res.returncode != 0:
        lines = [ln for ln in res.stderr.decode("utf-8", "replace").splitlines() if ln.strip()]
        raise ToolError("无法解析视频：" + (lines[0] if lines else "ffprobe 返回错误"))
    try:
        data = json.loads(res.stdout.decode("utf-8", "replace") or "{}")
    except ValueError:
        raise ToolError("无法解析视频：ffprobe 输出格式异常")

    streams = data.get("streams") or []
    if not streams:
        raise ToolError("文件里没有视频流，无法播放")
    stream = streams[0]
    try:
        width = int(stream.get("width") or 0)
        height = int(stream.get("height") or 0)
    except (TypeError, ValueError):
        width = height = 0
    if width <= 0 or height <= 0:
        raise ToolError("无法获取视频画面尺寸")

    fps = _parse_rate(stream.get("avg_frame_rate")) or _parse_rate(stream.get("r_frame_rate"))
    if fps <= 0:
        fps = 25.0
    fps = max(1.0, min(fps, 120.0))

    rotation = 0
    try:
        tags = stream.get("tags") or {}
        if tags.get("rotate") not in (None, ""):
            rotation = int(float(tags["rotate"]))
        for sd in stream.get("side_data_list") or []:
            if sd.get("rotation") not in (None, ""):
                rotation = int(float(sd["rotation"]))
    except (TypeError, ValueError):
        rotation = 0
    if abs(rotation) % 180 == 90:
        width, height = height, width

    duration = _parse_float((data.get("format") or {}).get("duration")) or _parse_float(stream.get("duration"))
    return VideoInfo(width, height, fps, duration)


# --------------------------------------------------------------------------
# 图形界面
# --------------------------------------------------------------------------

def _run_gui(path, kind, payload, options):
    import tkinter as tk
    from tkinter import ttk
    from PIL import Image, ImageOps, ImageTk

    root = tk.Tk()
    root.title(os.path.basename(path))
    screen_w, screen_h = root.winfo_screenwidth(), root.winfo_screenheight()
    max_w = max(200, int(screen_w * 0.72))
    max_h = max(150, int(screen_h * 0.55))

    result = {"value": CANCELLED_TEXT}
    state = {"player": None, "photo": None}

    def close():
        player = state["player"]
        if player is not None:
            player.stop()
        root.destroy()

    def choose(text):
        result["value"] = text
        close()

    def cancel(event=None):
        result["value"] = CANCELLED_TEXT
        close()
        return "break"

    # ------------------------------ 视频播放器 ------------------------------
    class VideoPlayer:
        def __init__(self, label, video_path, ffmpeg_exe, info, width, height):
            self.label = label
            self.path = video_path
            self.ffmpeg = ffmpeg_exe
            self.fps = info.fps
            self.duration = info.duration if (info.duration and info.duration > 0) else 0.0
            self.w = width
            self.h = height
            self.frame_bytes = width * height * 3
            self.interval = max(1, int(round(1000.0 / info.fps)))
            self.proc = None
            self.paused = False
            self.closed = False
            self.dragging = False
            self.updating = False
            self.failed = False
            self.after_id = None
            self.start_time = 0.0
            self.frame_idx = 0
            self.photo = None

            ctrl = tk.Frame(root)
            ctrl.pack(side="top", fill="x", padx=12, pady=(0, 4))
            self.btn = ttk.Button(ctrl, text="暂停", width=6, command=self.toggle_pause)
            self.btn.pack(side="left")
            self.time_label = ttk.Label(ctrl, text="00:00", width=17, anchor="e")
            self.time_label.pack(side="right")
            self.scale = None
            if self.duration > 0:
                self.scale = ttk.Scale(
                    ctrl, from_=0.0, to=self.duration, orient="horizontal", command=self._on_scale
                )
                self.scale.pack(side="left", fill="x", expand=True, padx=8)
                self.scale.bind("<ButtonRelease-1>", self._on_scale_release)
            self._set_time_text(0.0)
            root.after(30, self.start)

        # ---- 生命周期 ----
        def start(self):
            if self.closed or self.failed:
                return
            if not self._begin(0.0):
                self._show_error("无法解码视频")
                return
            if not self.paused:
                self._schedule()

        def stop(self):
            self.closed = True
            if self.after_id is not None:
                try:
                    root.after_cancel(self.after_id)
                except Exception:
                    pass
                self.after_id = None
            self._terminate()

        # ---- 播放循环 ----
        def _schedule(self):
            if self.closed or self.failed or self.paused or self.dragging:
                return
            if self.after_id is None:
                self.after_id = root.after(self.interval, self._tick)

        def _tick(self):
            self.after_id = None
            if self.closed or self.failed or self.paused or self.dragging:
                return
            data = self._read_frame()
            if data is None:
                # 播到结尾，从头循环
                if not self._begin(0.0):
                    self._show_error("无法解码视频")
                    return
            else:
                self._display(data)
                self.frame_idx += 1
            self._update_progress()
            self._schedule()

        def _begin(self, t):
            """从 t 秒处启动 ffmpeg 并显示第一帧。"""
            self._terminate()
            self.start_time = t
            self.frame_idx = 0
            self.proc = self._spawn(t)
            data = self._read_frame()
            if data is None:
                self._terminate()
                return False
            self._display(data)
            self.frame_idx = 1
            self._update_progress()
            return True

        # ---- 子进程 ----
        def _spawn(self, t):
            cmd = [self.ffmpeg, "-nostdin", "-v", "error"]
            if t > 0.01:
                cmd += ["-ss", f"{t:.3f}"]
            cmd += [
                "-i", self.path, "-map", "0:v:0",
                "-vf", f"scale={self.w}:{self.h}",
                "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
            ]
            return subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW,
            )

        def _terminate(self):
            proc = self.proc
            self.proc = None
            if proc is None:
                return
            try:
                proc.terminate()
            except Exception:
                pass
            try:
                proc.stdout.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

        def _read_frame(self):
            proc = self.proc
            if proc is None:
                return None
            try:
                buf = proc.stdout.read(self.frame_bytes)
            except (ValueError, OSError):
                return None
            if buf is None or len(buf) < self.frame_bytes:
                return None
            return buf

        # ---- 显示 ----
        def _display(self, data):
            img = Image.frombytes("RGB", (self.w, self.h), data)
            self.photo = ImageTk.PhotoImage(img)
            self.label.configure(image=self.photo, text="")

        def _show_error(self, message):
            self.failed = True
            self.paused = True
            self._terminate()
            self.label.configure(
                image="", text=message, fg="#dddddd", font=("Microsoft YaHei UI", 12)
            )
            try:
                self.btn.configure(state="disabled")
                if self.scale is not None:
                    self.scale.configure(state="disabled")
            except Exception:
                pass

        # ---- 控件回调 ----
        def toggle_pause(self):
            if self.closed or self.failed:
                return
            self.paused = not self.paused
            self.btn.configure(text="播放" if self.paused else "暂停")
            if self.paused:
                if self.after_id is not None:
                    try:
                        root.after_cancel(self.after_id)
                    except Exception:
                        pass
                    self.after_id = None
            else:
                self._schedule()

        def _on_scale(self, value):
            if self.updating or self.failed:
                return
            try:
                t = float(value)
            except (TypeError, ValueError):
                return
            self.dragging = True
            self._set_time_text(max(0.0, min(t, self.duration)))

        def _on_scale_release(self, event=None):
            if self.failed or self.closed or self.scale is None:
                return
            self.dragging = False
            try:
                t = float(self.scale.get())
            except (TypeError, ValueError):
                return
            self.seek(t)

        def seek(self, t):
            if self.closed or self.failed:
                return
            t = max(0.0, min(float(t), self.duration))
            if self.after_id is not None:
                try:
                    root.after_cancel(self.after_id)
                except Exception:
                    pass
                self.after_id = None
            if not self._begin(t):
                # 定位到最末尾可能没有帧，回退到开头
                if not self._begin(0.0):
                    self._show_error("无法解码视频")
                    return
            if not self.paused:
                self._schedule()

        # ---- 进度 ----
        def _set_time_text(self, t):
            if self.duration > 0:
                text = f"{fmt_time(t)} / {fmt_time(self.duration)}"
            else:
                text = fmt_time(t)
            self.time_label.configure(text=text)

        def _update_progress(self):
            t = self.start_time + self.frame_idx / self.fps
            if self.duration > 0:
                t = min(t, self.duration)
            self._set_time_text(t)
            if self.scale is not None:
                self.updating = True
                try:
                    self.scale.set(t)
                finally:
                    self.updating = False

    # ------------------------------ 预览区 ------------------------------
    photo = None
    if kind == "image":
        im = ImageOps.exif_transpose(payload)
        disp_w, disp_h = fit_size(im.width, im.height, max_w, max_h)
        if im.mode in ("RGBA", "LA", "P", "PA"):
            rgba = im.convert("RGBA")
            background = Image.new("RGBA", rgba.size, (0, 0, 0, 255))
            im = Image.alpha_composite(background, rgba).convert("RGB")
        else:
            im = im.convert("RGB")
        if (im.width, im.height) != (disp_w, disp_h):
            im = im.resize((disp_w, disp_h), Image.Resampling.LANCZOS)
        photo = ImageTk.PhotoImage(im)
    else:
        info, ffmpeg_exe = payload
        disp_w, disp_h = fit_size(info.width, info.height, max_w, max_h)
        disp_w = max(2, disp_w - disp_w % 2)
        disp_h = max(2, disp_h - disp_h % 2)

    preview = tk.Frame(root, width=disp_w, height=disp_h, bg="#000000")
    preview.pack_propagate(False)
    preview.pack(side="top", padx=12, pady=(12, 8))
    preview_label = tk.Label(preview, bg="#000000", bd=0, highlightthickness=0)
    preview_label.pack(expand=True)

    if photo is not None:
        state["photo"] = photo
        preview_label.configure(image=photo)
    else:
        player = VideoPlayer(preview_label, path, ffmpeg_exe, info, disp_w, disp_h)
        state["player"] = player

    # ------------------------------ 选项区 ------------------------------
    first_btn = None
    if options:
        opt_frame = tk.Frame(root)
        opt_frame.pack(side="top", fill="x", padx=9, pady=(6, 2))
        cols = min(3, len(options))
        for i, text in enumerate(options):
            btn = tk.Button(
                opt_frame, text=text, wraplength=260, justify="center",
                padx=10, pady=5, cursor="hand2",
                command=lambda t=text: choose(t),
            )
            btn.grid(row=i // cols, column=i % cols, sticky="ew", padx=3, pady=3)
            if i == 0:
                first_btn = btn
        for c in range(cols):
            opt_frame.grid_columnconfigure(c, weight=1, uniform="optcol")

    # ------------------------------ 自定义输入 ------------------------------
    def on_entry_return(event=None):
        text = entry.get().strip()
        if not text:
            root.bell()
            return "break"
        choose(text)
        return "break"

    entry_frame = tk.Frame(root)
    entry_frame.pack(side="top", fill="x", padx=12, pady=(8, 12))
    tk.Label(entry_frame, text="自定义：").pack(side="left")
    entry = ttk.Entry(entry_frame)
    entry.pack(side="left", fill="x", expand=True, ipady=3)
    entry.bind("<Return>", on_entry_return)

    # ------------------------------ 窗口行为 ------------------------------
    root.protocol("WM_DELETE_WINDOW", cancel)
    root.bind("<Escape>", cancel)

    root.minsize(420, 1)
    root.update_idletasks()
    win_w = root.winfo_reqwidth()
    win_h = root.winfo_reqheight()
    pos_x = max(0, (screen_w - win_w) // 2)
    pos_y = max(0, (screen_h - win_h) // 2)
    root.geometry(f"+{pos_x}+{pos_y}")

    root.lift()
    root.focus_force()
    target = first_btn if first_btn is not None else entry
    target.focus_set()

    root.mainloop()
    return result["value"]


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(
        prog="eyes-on",
        description="让人类帮 AI 看一眼：弹窗预览图片 / 播放视频，从传入的选项或自定义输入中选择一项，并把结果输出到命令行。",
        epilog="示例：eyes-on photo.jpg -o 保留 -o 删除 -o 稍后处理",
    )
    parser.add_argument("file", help="图片或视频文件路径")
    parser.add_argument(
        "-o", "--option", dest="options", action="append", default=[], metavar="选项",
        help="可选项文本，可重复传入多个",
    )
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if not check_dependencies():
        return EXIT_ERROR

    options = [opt for opt in args.options if opt.strip()]
    try:
        path, kind, payload = resolve_input(args.file)
        if kind == "video":
            ffmpeg_exe = find_program("ffmpeg")
            ffprobe_exe = find_program("ffprobe")
            info = probe_video(path, ffprobe_exe)
            payload = (info, ffmpeg_exe)
        result = _run_gui(path, kind, payload, options)
    except ToolError as exc:
        sys.stderr.write(f"错误：{exc}\n")
        return EXIT_ERROR
    except Exception as exc:  # 兜底：不让未预期异常直接刷 traceback 给用户
        sys.stderr.write(f"错误：{type(exc).__name__}: {exc}\n")
        return EXIT_ERROR

    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass
    print(result)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
