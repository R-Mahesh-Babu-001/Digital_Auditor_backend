"""Virtual Xvfb display and live MJPEG screen-stream manager for headed Chromium."""
import asyncio
import logging
import os
import socket
from typing import AsyncGenerator, Optional

logger = logging.getLogger(__name__)


def _find_free_display(start: int = 110, end: int = 199) -> int:
    """Find an unused X11 display number."""
    for num in range(start, end + 1):
        lock_file = f"/tmp/.X{num}-lock"
        sock_file = f"/tmp/.X11-unix/X{num}"
        if not os.path.exists(lock_file) and not os.path.exists(sock_file):
            return num
    raise RuntimeError("No free Xvfb display numbers available")


class VirtualDisplay:
    """Manages a dedicated Xvfb virtual display and ffmpeg x11grab MJPEG stream."""

    def __init__(self, width: int = 1280, height: int = 800):
        self.width = width
        self.height = height
        self.display_num: Optional[int] = None
        self.display_str: Optional[str] = None
        self._xvfb_proc: Optional[asyncio.subprocess.Process] = None
        self._active = False

    async def start(self) -> str:
        if self._active and self.display_str:
            return self.display_str

        self.display_num = _find_free_display()
        self.display_str = f":{self.display_num}"

        self._xvfb_proc = await asyncio.create_subprocess_exec(
            "Xvfb",
            self.display_str,
            "-screen",
            "0",
            f"{self.width}x{self.height}x24",
            "-ac",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )

        # Wait briefly for Xvfb socket to become ready
        for _ in range(20):
            if self._xvfb_proc.returncode is not None:
                raise RuntimeError(f"Xvfb exited prematurely with code {self._xvfb_proc.returncode}")
            if os.path.exists(f"/tmp/.X11-unix/X{self.display_num}") or os.path.exists(
                f"/tmp/.X{self.display_num}-lock"
            ):
                break
            await asyncio.sleep(0.1)

        self._active = True
        logger.info("Started Xvfb virtual display on %s (%dx%d)", self.display_str, self.width, self.height)
        return self.display_str

    async def stream_mjpeg(self, framerate: int = 12) -> AsyncGenerator[bytes, None]:
        """Stream live MJPEG frames from the Xvfb display including the X11 mouse cursor."""
        if not self._active or not self.display_str:
            return

        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "x11grab",
            "-draw_mouse",
            "1",
            "-framerate",
            str(framerate),
            "-video_size",
            f"{self.width}x{self.height}",
            "-i",
            self.display_str,
            "-f",
            "mjpeg",
            "-q:v",
            "6",
            "-",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )

        buf = bytearray()
        soi = b"\xff\xd8"
        eoi = b"\xff\xd9"

        try:
            assert proc.stdout is not None
            while self._active:
                chunk = await proc.stdout.read(16384)
                if not chunk:
                    break
                buf.extend(chunk)

                while True:
                    start_idx = buf.find(soi)
                    if start_idx == -1:
                        buf.clear()
                        break
                    end_idx = buf.find(eoi, start_idx + 2)
                    if end_idx == -1:
                        if start_idx > 0:
                            del buf[:start_idx]
                        break

                    frame = bytes(buf[start_idx : end_idx + 2])
                    del buf[: end_idx + 2]
                    yield (
                        b"--frame\r\n"
                        b"Content-Type: image/jpeg\r\n"
                        + f"Content-Length: {len(frame)}\r\n\r\n".encode("ascii")
                        + frame
                        + b"\r\n"
                    )
        except asyncio.CancelledError:
            pass
        finally:
            if proc.returncode is None:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

    async def stop(self) -> None:
        self._active = False
        if self._xvfb_proc and self._xvfb_proc.returncode is None:
            try:
                self._xvfb_proc.terminate()
                await asyncio.wait_for(self._xvfb_proc.wait(), timeout=2.0)
            except Exception:
                try:
                    self._xvfb_proc.kill()
                except Exception:
                    pass
        self._xvfb_proc = None
        if self.display_num is not None:
            logger.info("Stopped Xvfb virtual display :%d", self.display_num)
        self.display_num = None
        self.display_str = None
