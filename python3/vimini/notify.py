import math
import struct
import subprocess
import threading
import vim

from vimini import util

_APLAY_SAMPLE_RATE = 22050
_CHIME_PCM_CACHE = None


def _generate_chime_pcm():
    """
    Generates a short (~0.25s) two-tone soft sine notification chime as
    signed 16-bit little-endian mono PCM at 22050 Hz, caching the result
    in memory after first generation.
    """
    global _CHIME_PCM_CACHE
    if _CHIME_PCM_CACHE is not None:
        return _CHIME_PCM_CACHE

    sample_rate = _APLAY_SAMPLE_RATE
    # Two-tone chime: 880 Hz (0.11s) -> 1175 Hz (0.14s), ~0.25s total
    notes = (
        (880.0, 0.11),
        (1175.0, 0.14),
    )
    amplitude = 0.25 * 32767
    samples = []

    for freq, duration in notes:
        num_samples = int(sample_rate * duration)
        fade_len = max(1, min(int(sample_rate * 0.015), num_samples // 2))
        for i in range(num_samples):
            t = i / sample_rate
            if i < fade_len:
                env = i / fade_len
            elif i >= num_samples - fade_len:
                env = (num_samples - 1 - i) / fade_len
            else:
                env = 1.0
            val = int(round(amplitude * env * math.sin(2.0 * math.pi * freq * t)))
            val = max(-32768, min(32767, val))
            samples.append(val)

    _CHIME_PCM_CACHE = struct.pack(f"<{len(samples)}h", *samples)
    return _CHIME_PCM_CACHE


def _play_aplay_pcm(pcm_bytes):
    """
    Pipes PCM audio bytes to `aplay` asynchronously.
    Silently catches and logs any errors so Vim is never blocked or disrupted.
    """
    proc = None
    try:
        proc = subprocess.Popen(
            [
                "aplay",
                "-q",
                "-f",
                "S16_LE",
                "-r",
                str(_APLAY_SAMPLE_RATE),
                "-c",
                "1",
                "-",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        proc.communicate(input=pcm_bytes, timeout=5)
    except Exception as e:
        util.log_info(f"aplay notification failed: {e}")
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=1)
            except Exception:
                pass


def notify_chat_user(mode):
    """
    Notifies the user when ViminiChat requires user action according to `mode`:
      - "Off" (or empty/unrecognized): no-op
      - "Terminal Bell": rings the terminal bell via Vim's `execute "normal! \\<Esc>"`
      - "aplay": plays a short chime asynchronously via `aplay`
    """
    if not isinstance(mode, str):
        return
    norm = mode.strip().lower()
    if not norm or norm == "off":
        return

    if norm == "terminal bell":
        try:
            vim.command('execute "normal! \\<Esc>"')
        except Exception as e:
            util.log_info(f"Terminal bell notification failed: {e}")
        return

    if norm == "aplay":
        try:
            pcm_bytes = _generate_chime_pcm()
            thread = threading.Thread(
                target=_play_aplay_pcm,
                args=(pcm_bytes,),
                daemon=True,
            )
            thread.start()
        except Exception as e:
            util.log_info(f"Failed to start aplay notification thread: {e}")
        return
