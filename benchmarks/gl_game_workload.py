"""OpenGL 3D world-streaming game workload using X11 + GLX + Mesa/OpenGL and PagedArena.

Streams procedural world-chunk RGBA textures through a PagedArena (local RAM LRU
cache + optional remote memory nodes over TCP) and renders animated 3D textured
geometry in a real hardware-accelerated OpenGL window on DISPLAY.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import statistics
import time
from dataclasses import dataclass, asdict
from typing import Optional

import numpy as np
import psutil

from megaram.pager import PagedArena, RemotePageFaultError


class _XVisualInfo(ctypes.Structure):
    _fields_ = [
        ("visual", ctypes.c_void_p),
        ("visualid", ctypes.c_ulong),
        ("screen", ctypes.c_int),
        ("depth", ctypes.c_int),
        ("c_class", ctypes.c_int),
        ("red_mask", ctypes.c_ulong),
        ("green_mask", ctypes.c_ulong),
        ("blue_mask", ctypes.c_ulong),
        ("colormap_size", ctypes.c_int),
        ("bits_per_rgb", ctypes.c_int),
    ]


class _XSetWindowAttributes(ctypes.Structure):
    _fields_ = [
        ("background_pixmap", ctypes.c_ulong),
        ("background_pixel", ctypes.c_ulong),
        ("border_pixmap", ctypes.c_ulong),
        ("border_pixel", ctypes.c_ulong),
        ("bit_gravity", ctypes.c_int),
        ("win_gravity", ctypes.c_int),
        ("backing_store", ctypes.c_int),
        ("backing_planes", ctypes.c_ulong),
        ("backing_pixel", ctypes.c_ulong),
        ("save_under", ctypes.c_int),
        ("event_mask", ctypes.c_long),
        ("do_not_propagate_mask", ctypes.c_long),
        ("override_redirect", ctypes.c_int),
        ("colormap", ctypes.c_ulong),
        ("cursor", ctypes.c_ulong),
    ]


class GLWindow:
    """Minimal hardware-accelerated X11/GLX OpenGL window via ctypes."""

    def __init__(self, width: int = 640, height: int = 480, title: str = "MEGA RAM GAMING CLUSTER") -> None:
        self.width = width
        self.height = height
        self.x11 = ctypes.CDLL("libX11.so.6")
        self.glx = ctypes.CDLL("libGLX.so.0")
        self.gl = ctypes.CDLL("libGL.so.1")
        self._bind_signatures()

        self.dpy = self.x11.XOpenDisplay(None)
        if not self.dpy:
            raise RuntimeError("XOpenDisplay failed (no DISPLAY available)")
        screen = self.x11.XDefaultScreen(self.dpy)
        root = self.x11.XRootWindow(self.dpy, screen)

        # GLX_RGBA=4, GLX_DOUBLEBUFFER=5, GLX_DEPTH_SIZE=12, None=0
        attrs = (ctypes.c_int * 6)(4, 5, 12, 16, 0, 0)
        vi_ptr = self.glx.glXChooseVisual(self.dpy, screen, attrs)
        if not vi_ptr:
            self.x11.XCloseDisplay(self.dpy)
            raise RuntimeError("glXChooseVisual failed")
        vi = vi_ptr.contents

        cmap = self.x11.XCreateColormap(self.dpy, root, vi.visual, 0)
        swa = _XSetWindowAttributes()
        swa.colormap = cmap
        swa.event_mask = 0x8000  # ExposureMask
        # CWColormap (1<<13) | CWEventMask (1<<11)
        self.win = self.x11.XCreateWindow(
            self.dpy,
            root,
            0,
            0,
            width,
            height,
            0,
            vi.depth,
            1,  # InputOutput
            vi.visual,
            (1 << 13) | (1 << 11),
            ctypes.byref(swa),
        )
        self.x11.XStoreName(self.dpy, self.win, title.encode("utf-8"))
        self.x11.XMapWindow(self.dpy, self.win)
        self.x11.XFlush(self.dpy)

        self.ctx = self.glx.glXCreateContext(self.dpy, vi_ptr, None, 1)
        if not self.ctx:
            raise RuntimeError("glXCreateContext failed")
        if not self.glx.glXMakeCurrent(self.dpy, self.win, self.ctx):
            raise RuntimeError("glXMakeCurrent failed")

        self.renderer = (ctypes.c_char_p(self.gl.glGetString(0x1F01)).value or b"unknown").decode("utf-8", errors="replace")
        self.gl_version = (ctypes.c_char_p(self.gl.glGetString(0x1F02)).value or b"unknown").decode("utf-8", errors="replace")

        self.gl.glViewport(0, 0, width, height)
        self.gl.glEnable(0x0B71)  # GL_DEPTH_TEST
        self.gl.glEnable(0x0DE1)  # GL_TEXTURE_2D
        self.tex_id = ctypes.c_uint(0)
        self.gl.glGenTextures(1, ctypes.byref(self.tex_id))
        self.gl.glBindTexture(0x0DE1, self.tex_id.value)
        self.gl.glTexParameteri(0x0DE1, 0x2801, 0x2601)  # MIN_FILTER = LINEAR
        self.gl.glTexParameteri(0x0DE1, 0x2800, 0x2601)  # MAG_FILTER = LINEAR

    def _bind_signatures(self) -> None:
        self.x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        self.x11.XOpenDisplay.restype = ctypes.c_void_p
        self.x11.XDefaultScreen.argtypes = [ctypes.c_void_p]
        self.x11.XDefaultScreen.restype = ctypes.c_int
        self.x11.XRootWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.x11.XRootWindow.restype = ctypes.c_ulong
        self.x11.XCreateColormap.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_int]
        self.x11.XCreateColormap.restype = ctypes.c_ulong
        self.x11.XCreateWindow.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_int, ctypes.c_int,
            ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ctypes.c_int,
            ctypes.c_uint, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(_XSetWindowAttributes),
        ]
        self.x11.XCreateWindow.restype = ctypes.c_ulong
        self.x11.XStoreName.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_char_p]
        self.x11.XMapWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        self.x11.XFlush.argtypes = [ctypes.c_void_p]
        self.x11.XDestroyWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        self.x11.XCloseDisplay.argtypes = [ctypes.c_void_p]

        self.glx.glXChooseVisual.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
        self.glx.glXChooseVisual.restype = ctypes.POINTER(_XVisualInfo)
        self.glx.glXCreateContext.argtypes = [ctypes.c_void_p, ctypes.POINTER(_XVisualInfo), ctypes.c_void_p, ctypes.c_int]
        self.glx.glXCreateContext.restype = ctypes.c_void_p
        self.glx.glXMakeCurrent.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_void_p]
        self.glx.glXMakeCurrent.restype = ctypes.c_int
        self.glx.glXSwapBuffers.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        self.glx.glXDestroyContext.argtypes = [ctypes.c_void_p, ctypes.c_void_p]

        self.gl.glGetString.argtypes = [ctypes.c_uint]
        self.gl.glGetString.restype = ctypes.c_void_p
        self.gl.glViewport.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
        self.gl.glClearColor.argtypes = [ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float]
        self.gl.glClear.argtypes = [ctypes.c_uint]
        self.gl.glEnable.argtypes = [ctypes.c_uint]
        self.gl.glGenTextures.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_uint)]
        self.gl.glDeleteTextures.argtypes = [ctypes.c_int, ctypes.POINTER(ctypes.c_uint)]
        self.gl.glBindTexture.argtypes = [ctypes.c_uint, ctypes.c_uint]
        self.gl.glTexParameteri.argtypes = [ctypes.c_uint, ctypes.c_uint, ctypes.c_int]
        self.gl.glTexImage2D.argtypes = [
            ctypes.c_uint, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_int, ctypes.c_uint, ctypes.c_uint, ctypes.c_void_p,
        ]
        self.gl.glMatrixMode.argtypes = [ctypes.c_uint]
        self.gl.glLoadIdentity.argtypes = []
        self.gl.glRotatef.argtypes = [ctypes.c_float, ctypes.c_float, ctypes.c_float, ctypes.c_float]
        self.gl.glBegin.argtypes = [ctypes.c_uint]
        self.gl.glEnd.argtypes = []
        self.gl.glTexCoord2f.argtypes = [ctypes.c_float, ctypes.c_float]
        self.gl.glVertex3f.argtypes = [ctypes.c_float, ctypes.c_float, ctypes.c_float]
        self.gl.glFinish.argtypes = []

    def render_textured_quad_frame(self, tex_rgba: Optional[bytes], tex_w: int, tex_h: int, angle_deg: float) -> None:
        if tex_rgba is not None:
            # GL_RGBA = 0x1908, GL_UNSIGNED_BYTE = 0x1401
            self.gl.glBindTexture(0x0DE1, self.tex_id.value)
            self.gl.glTexImage2D(0x0DE1, 0, 0x1908, tex_w, tex_h, 0, 0x1908, 0x1401, tex_rgba)

        self.gl.glClearColor(0.06, 0.09, 0.14, 1.0)
        self.gl.glClear(0x4000 | 0x0100)  # COLOR_BUFFER_BIT | DEPTH_BUFFER_BIT
        self.gl.glMatrixMode(0x1700)  # GL_MODELVIEW
        self.gl.glLoadIdentity()
        self.gl.glRotatef(ctypes.c_float(angle_deg), ctypes.c_float(0.3), ctypes.c_float(1.0), ctypes.c_float(0.2))

        self.gl.glBegin(0x0007)  # GL_QUADS
        # Front face
        self.gl.glTexCoord2f(0.0, 0.0); self.gl.glVertex3f(-0.6, -0.6, 0.4)
        self.gl.glTexCoord2f(1.0, 0.0); self.gl.glVertex3f(0.6, -0.6, 0.4)
        self.gl.glTexCoord2f(1.0, 1.0); self.gl.glVertex3f(0.6, 0.6, 0.4)
        self.gl.glTexCoord2f(0.0, 1.0); self.gl.glVertex3f(-0.6, 0.6, 0.4)
        # Back face
        self.gl.glTexCoord2f(0.0, 0.0); self.gl.glVertex3f(-0.6, -0.6, -0.4)
        self.gl.glTexCoord2f(1.0, 0.0); self.gl.glVertex3f(0.6, -0.6, -0.4)
        self.gl.glTexCoord2f(1.0, 1.0); self.gl.glVertex3f(0.6, 0.6, -0.4)
        self.gl.glTexCoord2f(0.0, 1.0); self.gl.glVertex3f(-0.6, 0.6, -0.4)
        self.gl.glEnd()

        self.glx.glXSwapBuffers(self.dpy, self.win)
        self.gl.glFinish()

    def close(self) -> None:
        try:
            self.gl.glDeleteTextures(1, ctypes.byref(self.tex_id))
        except Exception:
            pass
        try:
            self.glx.glXMakeCurrent(self.dpy, 0, None)
            self.glx.glXDestroyContext(self.dpy, self.ctx)
            self.x11.XDestroyWindow(self.dpy, self.win)
            self.x11.XCloseDisplay(self.dpy)
        except Exception:
            pass


@dataclass
class GameWorkloadResult:
    scenario: str
    gl_renderer: str
    gl_version: str
    hardware_gl_active: bool
    num_chunks: int
    chunk_bytes: int
    total_working_set_mb: float
    local_cache_budget_mb: float
    frames_target: int
    frames_completed: int
    elapsed_s: float
    avg_fps: float
    one_percent_low_fps: float
    avg_frame_ms: float
    p95_frame_ms: float
    max_frame_ms: float
    stutter_frames_gt_33ms: int
    stutter_frames_gt_50ms: int
    process_rss_peak_mb: float
    cpu_percent_avg: float
    alloc_failures: int
    page_fault_failures: int
    remote_page_faults_in: int
    remote_evictions_out: int
    remote_bytes_transferred_mb: float
    avg_fault_latency_ms: float
    p95_fault_latency_ms: float
    error_message: Optional[str] = None

    def to_dict(self) -> dict:
        return asdict(self)


def generate_chunk_texture(chunk_idx: int, tex_w: int, tex_h: int) -> bytes:
    """Create deterministic RGBA texture bytes representing a streamed game world chunk."""
    y = np.arange(tex_h, dtype=np.int32)[:, None]
    x = np.arange(tex_w, dtype=np.int32)[None, :]
    r = (((x * 3 + chunk_idx * 37) ^ y) & 0xFF).astype(np.uint8)
    g = (((y * 5 + chunk_idx * 53) + x) & 0xFF).astype(np.uint8)
    b = (((x ^ y) + chunk_idx * 17) & 0xFF).astype(np.uint8)
    a = np.full((tex_h, tex_w), 255, dtype=np.uint8)
    rgba = np.stack([r, g, b, a], axis=-1)
    return rgba.tobytes()


def run_gl_game_workload(
    scenario: str,
    arena: PagedArena,
    num_chunks: int = 96,
    tex_w: int = 512,
    tex_h: int = 512,
    num_frames: int = 120,
    chunk_stride_per_frame: int = 1,
    use_gl: bool = True,
) -> GameWorkloadResult:
    """Run procedural 3D game texture-streaming loop against a PagedArena."""
    proc = psutil.Process(os.getpid())
    proc.cpu_percent(interval=None)
    chunk_bytes = tex_w * tex_h * 4  # e.g. 512x512x4 = 1 MiB per world chunk
    total_ws_mb = round((num_chunks * chunk_bytes) / (1024 * 1024), 2)
    local_cap_mb = round(arena.local_cache_bytes / (1024 * 1024), 2)

    gl_win: Optional[GLWindow] = None
    renderer = "headless-fallback"
    gl_ver = "none"
    hw_gl = False
    if use_gl:
        try:
            # Unlock vsync for real GPU + paging frame-time measurement
            os.environ.setdefault("vblank_mode", "0")
            gl_win = GLWindow(640, 480, title=f"MEGA RAM — {scenario}")
            renderer = gl_win.renderer
            gl_ver = gl_win.gl_version
            hw_gl = "llvmpipe" not in renderer.lower() and "softpipe" not in renderer.lower()
        except Exception:
            gl_win = None

    regions = []
    alloc_failures = 0
    fault_failures = 0
    err_msg: Optional[str] = None
    peak_rss = proc.memory_info().rss
    frame_times_ms: list[float] = []
    frames_completed = 0
    t_start = time.perf_counter()

    try:
        # Phase 1: Stream/load all world chunk textures into the arena (simulating open-world zone load)
        for idx in range(num_chunks):
            try:
                reg = arena.alloc_region(chunk_bytes, name=f"world_chunk_{idx}")
                tex_bytes = generate_chunk_texture(idx, tex_w, tex_h)
                arena.write_region(reg, 0, tex_bytes)
                regions.append(reg)
                peak_rss = max(peak_rss, proc.memory_info().rss)
            except MemoryError as exc:
                alloc_failures += 1
                err_msg = str(exc)
                break

        # Phase 2: Render frames cycling through hot + cold world chunks
        if not alloc_failures and regions:
            for f_idx in range(num_frames):
                ft0 = time.perf_counter()
                chunk_idx = (f_idx * chunk_stride_per_frame) % len(regions)
                try:
                    # Upload chunk texture from arena (triggers remote page fault if evicted!)
                    tex_bytes = arena.read_region(regions[chunk_idx], 0, chunk_bytes)
                except (RemotePageFaultError, MemoryError) as exc:
                    fault_failures += 1
                    err_msg = str(exc)
                    break

                if gl_win is not None:
                    gl_win.render_textured_quad_frame(tex_bytes, tex_w, tex_h, angle_deg=(f_idx * 4.0) % 360.0)
                frame_ms = (time.perf_counter() - ft0) * 1000.0
                frame_times_ms.append(frame_ms)
                frames_completed += 1
                peak_rss = max(peak_rss, proc.memory_info().rss)
    finally:
        if gl_win is not None:
            gl_win.close()

    elapsed_s = max(1e-6, time.perf_counter() - t_start)
    cpu_pct = proc.cpu_percent(interval=None)
    st = arena.stats()

    if frame_times_ms:
        sorted_ft = sorted(frame_times_ms)
        avg_ft = statistics.mean(frame_times_ms)
        p95_ft = sorted_ft[int(0.95 * (len(sorted_ft) - 1))]
        max_ft = sorted_ft[-1]
        # 1% low FPS = 1000 / p99 frame time
        p99_ft = sorted_ft[int(0.99 * (len(sorted_ft) - 1))]
        avg_fps = 1000.0 / avg_ft if avg_ft > 0 else 0.0
        low1_fps = 1000.0 / p99_ft if p99_ft > 0 else 0.0
        stutter_33 = sum(1 for x in frame_times_ms if x > 33.33)
        stutter_50 = sum(1 for x in frame_times_ms if x > 50.0)
    else:
        avg_ft = p95_ft = max_ft = avg_fps = low1_fps = 0.0
        stutter_33 = stutter_50 = 0

    remote_bytes_mb = round((st["bytes_paged_in"] + st["bytes_paged_out"]) / (1024 * 1024), 2)

    return GameWorkloadResult(
        scenario=scenario,
        gl_renderer=renderer,
        gl_version=gl_ver,
        hardware_gl_active=hw_gl,
        num_chunks=num_chunks,
        chunk_bytes=chunk_bytes,
        total_working_set_mb=total_ws_mb,
        local_cache_budget_mb=local_cap_mb,
        frames_target=num_frames,
        frames_completed=frames_completed,
        elapsed_s=round(elapsed_s, 3),
        avg_fps=round(avg_fps, 2),
        one_percent_low_fps=round(low1_fps, 2),
        avg_frame_ms=round(avg_ft, 2),
        p95_frame_ms=round(p95_ft, 2),
        max_frame_ms=round(max_ft, 2),
        stutter_frames_gt_33ms=stutter_33,
        stutter_frames_gt_50ms=stutter_50,
        process_rss_peak_mb=round(peak_rss / (1024 * 1024), 2),
        cpu_percent_avg=round(cpu_pct, 1),
        alloc_failures=alloc_failures or int(st["alloc_failures"]),
        page_fault_failures=fault_failures or int(st["fault_failures"]),
        remote_page_faults_in=int(st["page_faults_in"]),
        remote_evictions_out=int(st["page_evictions_out"]),
        remote_bytes_transferred_mb=remote_bytes_mb,
        avg_fault_latency_ms=float(st["avg_fault_latency_ms"]),
        p95_fault_latency_ms=float(st["p95_fault_latency_ms"]),
        error_message=err_msg,
    )


if __name__ == "__main__":
    import argparse
    import json

    parser = argparse.ArgumentParser()
    parser.add_argument("--verify-gl", action="store_true")
    args = parser.parse_args()
    if args.verify_gl:
        os.environ.setdefault("vblank_mode", "0")
        w = GLWindow(320, 240, "GL Verify")
        tex = generate_chunk_texture(0, 256, 256)
        t0 = time.perf_counter()
        for i in range(30):
            w.render_textured_quad_frame(tex, 256, 256, i * 12.0)
        dt = time.perf_counter() - t0
        info = {"renderer": w.renderer, "version": w.gl_version, "frames": 30, "fps": round(30.0 / dt, 2)}
        w.close()
        print(json.dumps(info, indent=2))
