"""Visual primitives for the desktop UI. Dimensions are in logical pixels."""

from __future__ import annotations

import tkinter as tk
import tkinter.font as tkfont
from pathlib import Path
from tkinter import ttk
from typing import Callable

from PIL import Image, ImageDraw, ImageTk

ASSETS = Path(__file__).with_name("assets")
BG = "#f4f6fa"
WHITE = "#ffffff"
INK = "#171e2e"
BODY = "#354156"
MUTED = "#67758b"
BLUE = "#2866ee"
PALE = "#eef4ff"
LINE = "#e5e9f0"
EDGE = "#d6dde8"
GREEN = "#118263"
RED = "#bf4047"


class Theme:
    def __init__(self, root: tk.Tk):
        self.root = root
        dpi = root.winfo_fpixels("1i")
        self.scale = max(1, round(dpi / 96 * 8) / 8)
        self.icons: dict[tuple, ImageTk.PhotoImage] = {}
        self.fonts: dict[tuple, tkfont.Font] = {}
        families = set(tkfont.families(root))
        self.family = next((name for name in ("Microsoft YaHei UI", "PingFang SC", "Noto Sans CJK SC")
                            if name in families), "TkDefaultFont")
        self.latin = "Segoe UI" if "Segoe UI" in families else self.family
        self._styles()

    def px(self, value: float) -> int:
        return round(value * self.scale)

    def font(self, size: int, bold=False, latin=False) -> tkfont.Font:
        key = size, bold, latin
        if key not in self.fonts:
            family = self.latin if latin else self.family
            self.fonts[key] = tkfont.Font(root=self.root, family=family, size=-self.px(size),
                                         weight="bold" if bold else "normal")
        return self.fonts[key]

    def _styles(self):
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.layout("Slim.Vertical.TScrollbar", [
            ("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
                ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
        style.configure("Slim.Vertical.TScrollbar", troughcolor=WHITE, bordercolor=WHITE,
                        background="#d4dbe7", lightcolor="#d4dbe7", darkcolor="#d4dbe7",
                        arrowsize=self.px(7), gripcount=0)
        style.map("Slim.Vertical.TScrollbar", background=[("active", "#aab8ce")])
        style.element_create("Picker.arrow", "image", self.icon("down", 16, MUTED))
        style.layout("Picker.TCombobox", [
            ("Picker.arrow", {"side": "right", "sticky": "ns"}),
            ("Combobox.textarea", {"sticky": "nswe"})])
        style.configure("Picker.TCombobox", foreground=INK, fieldbackground=WHITE,
                        background=WHITE, selectbackground=WHITE, selectforeground=INK)
        style.map("Picker.TCombobox", foreground=[("disabled", MUTED)], fieldbackground=[("readonly", WHITE)])
        self.root.option_add("*TCombobox*Listbox.font", self.font(14))
        self.root.option_add("*TCombobox*Listbox.background", WHITE)
        self.root.option_add("*TCombobox*Listbox.foreground", BODY)
        self.root.option_add("*TCombobox*Listbox.selectBackground", BLUE)

    def icon(self, name: str, size=20, color=BLUE) -> ImageTk.PhotoImage:
        key = name, size, color
        if key not in self.icons:
            image = _draw_symbol(name, color)
            width = self.px(size)
            height = round(width * image.height / image.width)
            image = image.resize((width, height), Image.Resampling.LANCZOS)
            self.icons[key] = ImageTk.PhotoImage(image, master=self.root)
        return self.icons[key]


# Draw at 6x so fine strokes and small check marks stay smooth at fractional DPI.
def _draw_symbol(name: str, color: str) -> Image.Image:
    scale = 6
    width = 42 if name.startswith("switch") else 24
    image = Image.new("RGBA", (width * scale, 24 * scale))
    draw = ImageDraw.Draw(image)

    def coords(*values):
        return tuple(round(v * scale) for v in values)

    def line(*points, fill=color, weight=1.9):
        draw.line(coords(*points), fill=fill, width=round(weight * scale), joint="curve")
        r = weight / 2
        for x, y in (points[:2], points[-2:]):
            draw.ellipse(coords(x-r, y-r, x+r, y+r), fill)

    def circle(x, y, radius, fill=None):
        draw.ellipse(coords(x-radius, y-radius, x+radius, y+radius),
                     fill=fill, outline=color if not fill else None, width=11)

    if name == "package":
        line(2.7, 7, 12, 2, 21.3, 7, 21.3, 17, 12, 22, 2.7, 17, 2.7, 7, 12, 12, 21.3, 7)
        line(12, 12, 12, 22)
        line(7.5, 4.5, 16.5, 9.5, 16.5, 13)
    elif name == "sliders":
        for y, x in ((5, 8), (12, 16), (19, 10)):
            line(2, y, x-2, y)
            circle(x, y, 2.6)
            line(x+2, y, 22, y)
    elif name == "car":
        line(4.5, 10, 6.5, 5.5, 8, 5, 16, 5, 17.5, 5.5, 19.5, 10)
        line(5, 10, 19, 10, 22, 13, 22, 18, 2, 18, 2, 13, 5, 10)
        for x in (5, 17):
            line(x, 14, x+2, 14)
            line(x-1, 19, x-1, 20)
        line(2, 9, 4, 10)
        line(20, 10, 22, 9)
    elif name == "folder":
        line(2, 18, 2, 5, 3, 4, 9, 4, 11, 7, 20, 7, 21, 8, 21, 11)
        line(2, 19, 5, 11, 22, 11, 19, 20, 3, 20, 2, 19)
    elif name == "file":
        line(5, 21, 5, 3, 6, 2, 14, 2, 20, 8, 20, 21, 19, 22, 6, 22, 5, 21)
        line(14, 2, 14, 8, 20, 8)
        line(9, 12, 15, 12)
        line(9, 16, 13, 16)
    elif name == "scan":
        for x, dx in ((3, 5), (21, -5)):
            for y, dy in ((3, 4), (21, -4)):
                line(x, y+dy, x, y, x+dx, y)
        line(3, 12, 21, 12)
    elif name in ("upload", "download"):
        start, end, arrow = (16, 3, 8) if name == "upload" else (3, 16, 11)
        line(12, start, 12, end)
        line(7, arrow, 12, end, 17, arrow)
        line(3, 15, 3, 20, 4, 21, 20, 21, 21, 20, 21, 15)
    elif name in ("down", "up"):
        y, tip = (9, 15) if name == "down" else (15, 9)
        line(5, y, 12, tip, 19, y)
    elif name == "back":
        line(10, 5, 3, 12, 10, 19)
        line(3, 12, 21, 12)
    elif name == "status":
        circle(12, 12, 11, "#dbf5eb")
        circle(12, 12, 6, "#13ae7e")
    elif name == "shield":
        line(12, 2, 21, 6, 20, 14, 17, 19, 12, 22, 7, 19, 4, 14, 3, 6, 12, 2)
        line(8, 12, 11, 15, 16, 9)
    elif name in ("info", "success", "error"):
        circle(12, 12, 10.8)
        if name == "success":
            line(7, 12, 10.5, 15.5, 17, 8.5)
        else:
            dot, a, b = (7, 11, 17) if name == "info" else (17, 7, 13)
            line(12, a, 12, b, weight=2.2)
            circle(12, dot, 1.3, color)
    elif name.startswith("switch"):
        draw.rounded_rectangle(coords(0, 0, 42, 24), 72, fill=color)
        circle(30 if name == "switch_on" else 12, 12, 9, WHITE)
    elif name in ("unchecked", "checked", "partial"):
        draw.rounded_rectangle(coords(1, 1, 23, 23), 34, fill=WHITE if name == "unchecked" else color,
                               outline=color, width=11)
        if name == "checked":
            line(6, 12, 10, 16, 18, 8, fill=WHITE, weight=2.6)
        elif name == "partial":
            line(6, 12, 18, 12, fill=WHITE, weight=2.6)
    else:
        raise ValueError(name)
    return image


class Surface(tk.Canvas):
    """A rounded background that also acts as a normal Tk geometry container."""

    def __init__(self, parent, theme: Theme, radius=10, fill=WHITE, border=EDGE, **kwargs):
        super().__init__(parent, width=1, height=1, bg=parent["bg"], bd=0, highlightthickness=0, **kwargs)
        self.theme = theme
        self.radius = theme.px(radius)
        self.fill = fill
        self.border = border
        self.bind("<Configure>", self.paint)

    def paint(self, _event=None):
        w, h = self.winfo_width(), self.winfo_height()
        if min(w, h) < 2:
            return
        # Only supersample the corners. The flat center can be any size.
        r = min(self.radius, (min(w, h)-1)//2)
        k = 4
        side = 2*r + 1
        img = Image.new("RGB", (side*k, side*k), self["bg"])
        ImageDraw.Draw(img).rounded_rectangle((0, 0, side*k-1, side*k-1), r*k,
                                              fill=self.fill, outline=self.border, width=k)
        img = img.resize((side, side), Image.Resampling.LANCZOS)
        full = img.resize((w, h), Image.Resampling.NEAREST) if not r else Image.new("RGB", (w, h), self.fill)
        if r:
            for left, x in ((0, 0), (r+1, w-r)):
                for top, y in ((0, 0), (r+1, h-r)):
                    full.paste(img.crop((left, top, left+r, top+r)), (x, y))
            if self.border:
                draw = ImageDraw.Draw(full)
                for y in (0, h-1):
                    draw.line((r, y, w-r-1, y), fill=self.border)
                for x in (0, w-1):
                    draw.line((x, r, x, h-r-1), fill=self.border)
        self._background = ImageTk.PhotoImage(full, master=self)
        self.delete("panel")
        self.create_image(0, 0, anchor="nw", image=self._background, tags="panel")
        self.tag_lower("panel")

    def focus_outline(self, target: tk.Widget):
        def recolor(color):
            self.border = color
            self.paint()
        target.bind("<FocusIn>", lambda _: recolor(BLUE))
        target.bind("<FocusOut>", lambda _: recolor(EDGE))


class Action(Surface):
    """Keyboard and pointer accessible button with a vector glyph and label."""

    def __init__(self, parent, theme, command: Callable, text="", icon="", style="plain",
                 width=0, height=36, size=14, bold=False, radius=9):
        super().__init__(parent, theme, radius=radius)
        self.command, self.text, self.icon, self.style = command, text, icon, style
        self.font = theme.font(size, bold)
        self.fixed_width = theme.px(width)
        self.hover = self.focused = False
        self.enabled = True
        self.configure(height=theme.px(height))
        for event, attr, value in (("<Enter>", "hover", True), ("<Leave>", "hover", False),
                                   ("<FocusIn>", "focused", True), ("<FocusOut>", "focused", False)):
            self.bind(event, lambda e, a=attr, v=value: self._highlight(a, v))
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<space>", lambda e: self.invoke())
        self.bind("<Return>", lambda e: self.invoke())
        self.set()

    def _highlight(self, attr, value):
        setattr(self, attr, value)
        self.paint()

    def _release(self, event):
        if 0 <= event.x < self.winfo_width() and 0 <= event.y < self.winfo_height():
            self.invoke()

    def invoke(self):
        if self.enabled:
            self.command()

    def set(self, text=None, icon=None, style=None, enabled=None):
        if text is not None:
            self.text = text
        if icon is not None:
            self.icon = icon
        if style is not None:
            self.style = style
        if enabled is not None:
            self.enabled = enabled
        width = self.font.measure(self.text) + self.theme.px((22 if self.style != "plain" else 10)
                                                            + (26 if self.icon else 0))
        self.configure(width=self.fixed_width or width, takefocus=self.enabled,
                       cursor="hand2" if self.enabled else "arrow")
        self.paint()

    def paint(self, _event=None):
        if self.winfo_width() <= 1:
            return
        bg = self["bg"]
        fill, hover, ink, border = {
            "primary": (BLUE, "#1855d7", WHITE, None),
            "outline": (WHITE, PALE, BODY, EDGE),
            "plain": (bg, PALE, MUTED, None),
            "active": (WHITE, WHITE, BLUE, LINE),
            "link": (bg, PALE, BLUE, None),
        }[self.style]
        if not self.enabled:
            fill, ink = ("#e9edf4" if self.style == "primary" else bg), "#77859b"
        elif self.hover:
            fill = hover
        self.fill, self.border = fill, BLUE if self.focused else border
        super().paint()
        self.delete("label")
        x, y = self.winfo_width()/2, self.winfo_height()/2
        if self.icon:
            offset = (self.font.measure(self.text) + self.theme.px(7))/2 if self.text else 0
            self.create_image(x-offset, y, image=self.theme.icon(self.icon, 18, ink), tags="label")
            x += self.theme.px(12)
        if self.text:
            self.create_text(x, y, text=self.text, fill=ink, font=self.font, tags="label")


class ScrollPanel(tk.Frame):
    def __init__(self, parent, theme: Theme):
        super().__init__(parent, bg=WHITE)
        self.step = theme.px(48)
        self.canvas = tk.Canvas(self, bg=WHITE, width=1, height=1, yscrollincrement=1,
                                highlightthickness=0, bd=0)
        self.bar = ttk.Scrollbar(self, orient="vertical", style="Slim.Vertical.TScrollbar",
                                 command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.bar.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.body = tk.Frame(self.canvas, bg=WHITE)
        self.window = self.canvas.create_window(0, 0, window=self.body, anchor="nw")
        self.canvas.bind("<Configure>", self._sync)
        self.body.bind("<Configure>", self._sync)

    def _sync(self, _event=None):
        height = self.body.winfo_reqheight()
        width = self.canvas.winfo_width()
        self.canvas.itemconfigure(self.window, width=width)
        self.canvas.configure(scrollregion=(0, 0, width, height))
        if height > self.canvas.winfo_height():
            self.bar.pack(side="right", fill="y")
        else:
            self.bar.pack_forget()
            self.canvas.yview_moveto(0)

    def scroll(self, event):
        if not self.bar.winfo_ismapped():
            return
        up = event.num == 4 or event.delta > 0
        self.canvas.yview_scroll(-self.step if up else self.step, "units")

    def reveal(self, widget):
        top = widget.winfo_rooty() - self.canvas.winfo_rooty()
        bottom = top + widget.winfo_height() - self.canvas.winfo_height()
        if top < 0 or bottom > 0:
            self.canvas.yview_scroll(top if top < 0 else bottom, "units")

