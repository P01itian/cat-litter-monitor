"""哒嘟监控桌面小插件 v16。

一个置顶小窗口，客厅在上、猫砂盆在下，可折叠成 1 个。
按钮：折叠/展开、透明、隐藏（只隐藏按钮栏，双击画面恢复）、✕ 关闭。
拖画面移动，右下角 ◢ 或滚轮缩放，画面比例固定 16:9 不变形。
前提：go2rtc 开着，本文件和 start-all.bat 放在同一文件夹。
"""
import os
import subprocess
import threading
import time
import tkinter as tk
import traceback

STREAMS = [("客厅", "dadu_water_hd"), ("猫砂盆", "dadu_litter_hd")]
FFMPEG = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                      "tools", "ffmpeg", "bin", "ffmpeg.exe")
W, H = 848, 480
BAR_H = 32  # 按钮栏高度，启动后按实际值校准


def pane_height(width):
    """单个画面高度：宽度按 848:480 比例。"""
    return round(width * H / W)


def window_height(width, mode, bar_visible, bar_h=BAR_H):
    return pane_height(width) * mode + (bar_h if bar_visible else 0)


class Reader:
    def __init__(self, src):
        self.src = src
        self.frame = None
        self.error = "连接中…"
        threading.Thread(target=self.loop, daemon=True).start()

    def loop(self):
        import numpy as np
        while True:
            try:
                cmd = [FFMPEG, "-hide_banner", "-loglevel", "error",
                       "-rtsp_transport", "tcp",
                       "-i", f"rtsp://127.0.0.1:8554/{self.src}",
                       "-an", "-vf", f"fps=5,scale={W}:{H}",
                       "-f", "rawvideo", "-pix_fmt", "bgr24", "-"]
                proc = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                size = W * H * 3
                while True:
                    data = proc.stdout.read(size)
                    if len(data) < size:
                        break
                    self.frame = np.frombuffer(data, np.uint8).reshape(H, W, 3).copy()
                    self.error = ""
                proc.kill()
                self.error = "流断了，重连中…"
            except Exception as exc:
                self.error = f"{type(exc).__name__}: {exc}"
            time.sleep(2)


class Widget:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("哒嘟监控")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.configure(bg="#111111")
        self.mode = 2            # 1 或 2 个画面
        self.bar_visible = True
        self.bar_h = BAR_H
        self.alpha = 1.0
        self.width = 420
        self.imgs = [None, None]
        self.readers = [Reader(s) for _, s in STREAMS]
        self._round_job = None

        self.root.grid_columnconfigure(0, weight=1)
        self.root.grid_rowconfigure(0, weight=1)
        self.root.grid_rowconfigure(1, weight=1)
        self.root.grid_rowconfigure(2, weight=0)

        self.labels = []
        for i in range(2):
            lbl = tk.Label(self.root, bg="#111111", fg="#cccccc",
                           text="连接中…", font=("Microsoft YaHei", 11))
            lbl.grid(row=i, column=0, sticky="nsew")
            lbl.bind("<ButtonPress-1>", self.drag_start)
            lbl.bind("<B1-Motion>", self.drag_move)
            lbl.bind("<Double-Button-1>", self.toggle_bar)
            self.labels.append(lbl)

        self.bar = tk.Frame(self.root, bg="#111111", height=BAR_H)
        self.mode_btn = tk.Button(self.bar, text="折叠成1个", command=self.toggle_mode,
                                  bg="#222222", fg="#ffffff", bd=0,
                                  font=("Microsoft YaHei", 10), padx=8)
        self.mode_btn.pack(side="left")
        for text, cmd in [("✕", lambda: os._exit(0)),
                          ("隐藏", self.toggle_bar),
                          ("透明", self.toggle_alpha)]:
            tk.Button(self.bar, text=text, command=cmd, bg="#222222", fg="#ffffff",
                      bd=0, font=("Microsoft YaHei", 10), padx=8).pack(side="right")
        try:
            self.grip = tk.Label(self.bar, text="◢", bg="#111111", fg="#888888",
                                 cursor="size_nw_se")
        except tk.TclError:
            self.grip = tk.Label(self.bar, text="◢", bg="#111111", fg="#888888")
        self.grip.pack(side="right")
        self.grip.bind("<ButtonPress-1>", self.grip_start)
        self.grip.bind("<B1-Motion>", self.grip_move)
        self.bar.grid(row=2, column=0, sticky="ew")
        self.bar.bind("<ButtonPress-1>", self.drag_start)
        self.bar.bind("<B1-Motion>", self.drag_move)

        self.root.bind("<MouseWheel>", self.resize)
        self.apply_geometry(40, 40)
        self.root.update_idletasks()
        actual = self.bar.winfo_height()
        if actual > 10:
            self.bar_h = actual
            self.apply_geometry()
        self.keep_top()
        self.schedule_round()
        self.refresh()
        self.root.mainloop()

    # ---------- 尺寸 ----------
    def apply_geometry(self, x=None, y=None):
        h = window_height(self.width, self.mode, self.bar_visible, self.bar_h)
        if x is None:
            x, y = self.root.winfo_x(), self.root.winfo_y()
        self.root.geometry(f"{self.width}x{h}+{x}+{y}")
        self.schedule_round()

    def set_width(self, width):
        self.width = max(240, min(1000, int(width)))
        self.apply_geometry()

    def toggle_mode(self):
        if self.mode == 2:
            self.mode = 1
            self.labels[1].grid_remove()
            self.root.grid_rowconfigure(1, weight=0)
            self.mode_btn.config(text="展开成2个")
        else:
            self.mode = 2
            self.labels[1].grid(row=1, column=0, sticky="nsew")
            self.root.grid_rowconfigure(1, weight=1)
            self.mode_btn.config(text="折叠成1个")
        self.apply_geometry()

    def toggle_bar(self, _event=None):
        """隐藏/恢复按钮栏；窗口高度跟着增减，画面不被拉伸。"""
        self.bar_visible = not self.bar_visible
        if self.bar_visible:
            self.bar.grid(row=2, column=0, sticky="ew")
        else:
            self.bar.grid_remove()
        self.apply_geometry()

    def grip_start(self, e):
        self._gw = self.width
        self._gx = e.x_root

    def grip_move(self, e):
        self.set_width(self._gw + e.x_root - self._gx)

    def resize(self, e):
        self.set_width(self.width + (40 if e.delta > 0 else -40))

    # ---------- 窗口 ----------
    def drag_start(self, e):
        self._x = e.x_root - self.root.winfo_x()
        self._y = e.y_root - self.root.winfo_y()

    def drag_move(self, e):
        self.root.geometry(f"+{e.x_root - self._x}+{e.y_root - self._y}")

    def toggle_alpha(self):
        self.alpha = 0.65 if self.alpha == 1.0 else 1.0
        self.root.attributes("-alpha", self.alpha)

    def keep_top(self):
        self.root.attributes("-topmost", True)
        self.root.lift()
        self.root.after(2000, self.keep_top)

    def schedule_round(self):
        if self._round_job:
            self.root.after_cancel(self._round_job)
        self._round_job = self.root.after(80, self.round_corners)

    def round_corners(self):
        self._round_job = None
        try:
            import ctypes
            w, h = self.root.winfo_width(), self.root.winfo_height()
            if w < 50 or h < 50:
                return
            hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id())
            rgn = ctypes.windll.gdi32.CreateRoundRectRgn(0, 0, w + 1, h + 1, 28, 28)
            ctypes.windll.user32.SetWindowRgn(hwnd, rgn, True)
        except Exception:
            pass

    # ---------- 画面 ----------
    def refresh(self):
        try:
            import cv2
            w = self.width
            h = pane_height(w)
            for i in range(self.mode):
                reader = self.readers[i]
                if reader.frame is not None:
                    frame = cv2.resize(reader.frame, (w, h))
                    ok, buf = cv2.imencode(".ppm", frame)
                    if ok:
                        img = tk.PhotoImage(data=buf.tobytes())
                        self.imgs[i] = img
                        self.labels[i].config(image=img, text="")
                else:
                    self.labels[i].config(image="", text=f"{STREAMS[i][0]} {reader.error}")
        except Exception:
            self.labels[0].config(image="", text=traceback.format_exc()[-300:])
        self.root.after(500, self.refresh)


if __name__ == "__main__":
    Widget()
