from __future__ import annotations

import threading
import tkinter as tk
from tkinter import messagebox


def _tray_image():
    from PIL import Image, ImageDraw

    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.ellipse((2, 2, 62, 62), fill=(37, 99, 235, 255))
    draw.rounded_rectangle((18, 16, 46, 48), radius=5, outline=(255, 255, 255, 255), width=3)
    return image


class TrayMixin:
    def _start_tray(self) -> None:
        if self._tray_icon is not None:
            return
        try:
            import pystray

            image = _tray_image()
        except Exception as exc:
            self._log(f"托盘图标创建失败: {exc}")
            return
        menu = pystray.Menu(
            pystray.MenuItem("显示窗口", self._tray_show, default=True),
            pystray.MenuItem("缩到托盘", self._tray_hide),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出并断开", self._tray_quit),
        )
        icon = pystray.Icon("feishu_bridge", image, "Feishu Agent Bridge", menu)
        self._tray_icon = icon
        self._tray_ready = True
        threading.Thread(target=self._run_tray, args=(icon,), name="tray", daemon=True).start()

    def _run_tray(self, icon) -> None:
        try:
            icon.run()
        except Exception as exc:
            self.events.put(("log", f"托盘运行失败: {exc}"))
            self._tray_ready = False
            self._tray_icon = None

    def _stop_tray(self) -> None:
        icon = self._tray_icon
        self._tray_icon = None
        self._tray_ready = False
        if icon is None:
            return
        try:
            icon.stop()
        except Exception:
            pass

    def _hide_to_tray(self) -> None:
        if not self._tray_ready:
            self._start_tray()
        if not self._tray_ready:
            if not self._closing:
                messagebox.showinfo("托盘", "托盘不可用，窗口将保持打开。")
            return
        try:
            self.root.withdraw()
        except tk.TclError:
            return
        if not self._tray_hinted:
            self._tray_hinted = True
            try:
                self._tray_icon.notify("已缩到右下角托盘。双击图标显示窗口，右键可退出并断开。")
            except Exception:
                pass
            self._log("已缩到右下角托盘。双击托盘图标显示窗口，右键选择「退出并断开」。")

    def _show_from_tray(self) -> None:
        if self._closing:
            return
        try:
            self.root.deiconify()
            self.root.state("normal")
            self.root.lift()
            self.root.focus_force()
        except tk.TclError:
            pass

    def _on_unmap(self, event: object) -> None:
        if self._closing or event.widget is not self.root:
            return
        try:
            if self.root.state() == "iconic":
                self._hide_to_tray()
        except tk.TclError:
            pass

    def _on_window_close(self) -> None:
        if self._tray_ready:
            self._hide_to_tray()
            return
        self._start_tray()
        if self._tray_ready:
            self._hide_to_tray()
            return
        self._quit_app()

    def _tray_show(self, _icon=None, _item=None) -> None:
        self.root.after(0, self._show_from_tray)

    def _tray_hide(self, _icon=None, _item=None) -> None:
        self.root.after(0, self._hide_to_tray)

    def _tray_quit(self, _icon=None, _item=None) -> None:
        self.root.after(0, self._quit_app)
