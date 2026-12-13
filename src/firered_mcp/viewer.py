"""Live tkinter viewer for the emulator framebuffer.

make_viewer(emu) returns a tick() callable suitable for
Emulator.frame_callback: it converts the RGBX framebuffer to a PPM
PhotoImage (no PIL needed) ~20x/sec and pumps Tk events cooperatively.
Closing the window stops updates; the emulation keeps running.
"""
import time


def make_viewer(emu, title: str = "firered-mcp duel (live)", scale: int = 2):
    import tkinter as tk

    root = tk.Tk()
    root.title(title)
    label = tk.Label(root)
    label.pack()
    state = {"next": 0.0, "closed": False}

    def tick():
        now = time.time()
        if state["closed"] or now < state["next"]:
            return
        state["next"] = now + 0.05
        try:
            w, h, raw = emu.video_rgba_bytes()
            rgb = bytearray(w * h * 3)
            rgb[0::3] = raw[0::4]
            rgb[1::3] = raw[1::4]
            rgb[2::3] = raw[2::4]
            ppm = f"P6\n{w} {h}\n255\n".encode() + bytes(rgb)
            img = tk.PhotoImage(data=ppm, format="PPM")
            if scale != 1:
                img = img.zoom(scale, scale)
            label.configure(image=img)
            label.image = img
            root.update()
        except Exception:
            state["closed"] = True

    def on_close():
        state["closed"] = True
        try:
            root.destroy()
        except Exception:
            pass

    root.protocol("WM_DELETE_WINDOW", on_close)
    return tick
