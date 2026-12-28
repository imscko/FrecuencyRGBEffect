import asyncio
import colorsys
import json
import math
import os
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import colorchooser, messagebox, ttk
from bleak import BleakClient
from PIL import Image, ImageDraw
import pystray
import numpy as np
import pyaudiowpatch as pyaudio
import psutil
import comtypes
from pycaw.pycaw import AudioUtilities, IAudioMeterInformation

DEFAULT_MAC = "BE:68:6A:00:4E:EA"
CHAR_UUID = "0000ee01-0000-1000-8000-00805f9b34fb"
BASE_DIR = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))
BUNDLE_DIR = getattr(sys, "_MEIPASS", BASE_DIR)
PROC_AUDIO_EXE = os.path.join(BUNDLE_DIR, "proc_audio.exe")
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")

PRESETS = {
    "Atardecer": ["#ff2a00", "#ff7b00", "#ff0066", "#6600cc"],
    "Cyberpunk": ["#00f0ff", "#ff00aa", "#7b00ff"],
    "Océano": ["#0022ff", "#00aaff", "#00ffcc", "#004488"],
    "Bosque": ["#00ff44", "#008822", "#88ff00", "#00cc88"],
    "Fuego": ["#ff0000", "#ff4400", "#ff8800", "#ff2200"],
    "Arcoíris": ["#ff0000", "#ff8800", "#ffff00", "#00ff00", "#0088ff", "#8800ff"],
}


def hex_to_rgb(hex_color: str):
    hex_color = hex_color.lstrip("#")
    return tuple(int(hex_color[i : i + 2], 16) for i in (0, 2, 4))


def rgb_to_hex(r: int, g: int, b: int):
    return f"#{max(0, min(255, int(r))):02x}{max(0, min(255, int(g))):02x}{max(0, min(255, int(b))):02x}"


def lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def lerp_color_accurate(c0: tuple[int, int, int], c1: tuple[int, int, int], t: float, gamma: float = 2.2):
    """Interpola entre dos colores RGB en espacio de luz lineal (corrección gamma)
    para evitar desvíos de tono (ej. que el cian se vuelva verde al bajar)."""
    out = []
    inv_gamma = 1.0 / gamma
    for a, b in zip(c0, c1):
        la = (a / 255.0) ** gamma
        lb = (b / 255.0) ** gamma
        lm = la + (lb - la) * t
        out.append((max(0.0, lm) ** inv_gamma) * 255.0)
    return out[0], out[1], out[2]


def list_audio_apps() -> list[str]:
    """Devuelve la lista de apps con sesión de audio activa en Windows (ej. Spotify.exe, chrome.exe)."""
    apps = set()
    try:
        comtypes.CoInitialize()
        sessions = AudioUtilities.GetAllSessions()
        for s in sessions:
            if s.Process and s.Process.name():
                apps.add(s.Process.name())
    except Exception:
        pass
    finally:
        try:
            comtypes.CoUninitialize()
        except Exception:
            pass
    return ["Todo el sistema"] + sorted(apps, key=str.lower)


def find_target_pid_for_app(app_name: str) -> int | None:
    """Obtiene primero el PID exacto de la sesión de audio activa (ej. Spotify.exe reproduciendo),
    con respaldo al PID raíz del árbol de procesos."""
    target = app_name.lower()
    best_pid = None
    best_score = -1.0
    try:
        comtypes.CoInitialize()
        for s in AudioUtilities.GetAllSessions():
            if s.Process and s.Process.name() and s.Process.name().lower() == target:
                peak = 0.0
                try:
                    peak = float(s._ctl.QueryInterface(IAudioMeterInformation).GetPeakValue())
                except Exception:
                    pass
                state_bonus = 0.01 if getattr(s, "State", 0) == 1 else 0.0
                score = peak + state_bonus
                if score > best_score:
                    best_score = score
                    best_pid = s.Process.pid
    except Exception:
        pass
    finally:
        try:
            comtypes.CoUninitialize()
        except Exception:
            pass
    if best_pid:
        return best_pid

    matching = {}
    try:
        for p in psutil.process_iter(["pid", "ppid", "name"]):
            nm = p.info.get("name")
            if nm and nm.lower() == target:
                matching[p.info["pid"]] = p.info.get("ppid", 0)
    except Exception:
        pass
    if not matching:
        return None
    for pid, ppid in matching.items():
        if ppid not in matching:
            return pid
    return next(iter(matching))


class SystemAudioAnalyzer:
    """Captura PCM real a baja latencia (saltos de 10.6 ms) con FFT deslizante de 2048 muestras (ventana Hann)
    y motor auto-adaptativo (AGC) para funcionar igual en cualquier canción, género o volumen sin saturar."""

    def __init__(self):
        self.running = False
        self.target_app = "Todo el sistema"
        self.sensitivity = 0.45  # 0.0 a 1.0 desde slider Velocidad
        self.audio_level = 0.0
        self.sub_bass_level = 0.0
        self.bass_level = 0.0
        self.mid_level = 0.0
        self.high_level = 0.0
        self.centroid = 0.5

        # Estado en tiempo real a ~94 Hz para Beats Pro 2 (cero golpes perdidos entre frames BLE)
        self.bp2_env = 0.0
        self.bp2_beat_id = 0
        self._reset_bp2_state()

        # Estado en tiempo real a ~94 Hz para Beats Pro 3 (Ritmo Studio: Bombo + Caja + PLL de BPM)
        self.bp3_env = 0.0
        self.bp3_kick_id = 0
        self.bp3_snare_blend = 0.0
        self._reset_bp3_state()

        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._proc: subprocess.Popen | None = None

    def _reset_bp3_state(self):
        self._bp3_time = 0.0
        self._bp3_last_hit_t = -1.0
        self._bp3_beat_period = 0.50
        self._bp3_bass_pad = 0.005
        self._bp3_prev_kp = 0.0
        self._bp3_prev_ce = 0.0
        self._bp3_avg_kp_exc = 0.003
        self._bp3_avg_kp_flux = 0.001
        self._bp3_avg_ce = 0.0005
        self._bp3_avg_c_flux = 0.0002
        self._bp3_kp_scale = 0.012
        self._bp3_c_scale = 0.001
        self._bp3_cd_kick = 0.0
        self._bp3_cd_snare = 0.0
        self._bp3_pending_snare = False
        self._bp3_hold_kick = 0.0
        self._bp3_last_is_snare = False
        self.bp3_env = 0.0
        self.bp3_snare_blend = 0.0

    def _reset_bp2_state(self):
        self._prev_sub = 0.0
        self._prev_punch = 0.0
        self._prev_mid = 0.0
        self._smooth_e = 0.0
        self._avg_e = 0.01
        self._valley_floor = 0.002
        self._avg_flux = 0.002
        self._song_scale = 0.030
        self._beat_peak_scale = 0.040
        self._gate_open = False
        self._hold_sec = 0.0
        self._below_cnt = 0
        self._note_peak = 0.02
        self._rel_thresh = 0.01
        self._cooldown_sec = 0.0
        self.bp2_env = 0.0

    def set_target_app(self, app_name: str):
        if app_name == self.target_app:
            return
        self.target_app = app_name
        if self.running:
            self.stop()
            self.start()

    def start(self):
        if self.running:
            return
        stop_ev = threading.Event()
        self._stop = stop_ev
        self._reset_bp2_state()
        self._reset_bp3_state()
        self.running = True
        target = self._loop_app if self.target_app != "Todo el sistema" else self._loop_system
        self._thread = threading.Thread(target=target, args=(stop_ev,), daemon=True)
        self._thread.start()

    def _kill_proc(self, proc):
        if proc is None:
            return
        try:
            proc.kill()
            proc.wait(timeout=0.3)
        except Exception:
            pass

    def stop(self):
        self._stop.set()
        self.running = False
        proc = self._proc
        self._proc = None
        self._kill_proc(proc)
        if self._thread is not None and self._thread.is_alive() and threading.current_thread() != self._thread:
            self._thread.join(timeout=0.5)
        self._thread = None
        self.audio_level = 0.0
        self.sub_bass_level = 0.0
        self.bass_level = 0.0
        self.mid_level = 0.0
        self.high_level = 0.0
        self.centroid = 0.5
        self.bp2_env = 0.0
        self.bp3_env = 0.0
        self.bp3_snare_blend = 0.0

    def _build_fft_masks(self, fft_size: int, rate: int):
        window = np.hanning(fft_size).astype(np.float32)
        freqs = np.fft.rfftfreq(fft_size, d=1.0 / rate)
        sub_mask = (freqs >= 35) & (freqs <= 115)
        punch_mask = (freqs > 115) & (freqs <= 260)
        bass_mask = (freqs >= 35) & (freqs <= 175)
        mid_mask = (freqs > 260) & (freqs <= 2200)
        high_mask = (freqs > 2200) & (freqs <= 9000)
        valid_mask = (freqs >= 40) & (freqs <= 8000)
        valid_freqs = freqs[valid_mask]
        bp3_kick_mask = (freqs >= 35) & (freqs <= 105)
        bp3_upper_kick_mask = (freqs > 105) & (freqs <= 195)
        bp3_clap_mask = (freqs >= 1600) & (freqs <= 7500)
        return (
            window, sub_mask, punch_mask, bass_mask, mid_mask, high_mask,
            valid_mask, valid_freqs, bp3_kick_mask, bp3_upper_kick_mask, bp3_clap_mask,
        )

    def _analyze_ring(self, ring: np.ndarray, hop_samples: np.ndarray, dt: float, masks):
        (
            window, sub_mask, punch_mask, bass_mask, mid_mask, high_mask,
            valid_mask, valid_freqs, bp3_kick_mask, bp3_upper_kick_mask, bp3_clap_mask,
        ) = masks
        fft_size = len(ring)

        rms = float(np.sqrt(np.mean(hop_samples * hop_samples)))
        lvl = min(1.0, rms * 4.5)
        self.audio_level = self.audio_level * 0.36 + lvl * 0.64

        fft_mag = (np.abs(np.fft.rfft(ring * window)) * 2.0) / fft_size

        # Energías reales SIN recortar (sin clipping a 1.0) para que nunca se quede ciego en canciones fuertes
        sub_e = float(np.sqrt(np.mean(fft_mag[sub_mask] ** 2))) if np.any(sub_mask) else 0.0
        punch_e = float(np.sqrt(np.mean(fft_mag[punch_mask] ** 2))) if np.any(punch_mask) else 0.0
        bass_e = float(np.sqrt(np.mean(fft_mag[bass_mask] ** 2))) if np.any(bass_mask) else 0.0
        mid_e = float(np.sqrt(np.mean(fft_mag[mid_mask] ** 2))) if np.any(mid_mask) else 0.0
        hi_e = float(np.sqrt(np.mean(fft_mag[high_mask] ** 2))) if np.any(high_mask) else 0.0

        # Auto-escala de la canción actual + piso de valle real entre notas
        rhythm_e = sub_e * 0.82 + punch_e * 0.52 + mid_e * 0.12
        self._smooth_e = self._smooth_e * 0.60 + rhythm_e * 0.40
        if rms > 0.0015 and rhythm_e > 1e-4:
            if rhythm_e > self._song_scale:
                self._song_scale = self._song_scale * 0.82 + rhythm_e * 0.18
            else:
                self._song_scale = self._song_scale * 0.997 + rhythm_e * 0.003

            if rhythm_e < self._valley_floor:
                self._valley_floor = self._valley_floor * 0.75 + rhythm_e * 0.25
            elif not self._gate_open:
                self._valley_floor = self._valley_floor * 0.985 + rhythm_e * 0.015

        norm_ref = max(0.012, self._song_scale * 1.35)
        self.sub_bass_level = min(1.0, (sub_e * 0.95) / norm_ref)
        self.bass_level = min(1.0, (bass_e * 1.05) / norm_ref)
        self.mid_level = self.mid_level * 0.40 + min(1.0, (mid_e * 2.2) / norm_ref) * 0.60
        self.high_level = self.high_level * 0.40 + min(1.0, (hi_e * 4.2) / norm_ref) * 0.60

        mags = fft_mag[valid_mask]
        mag_sum = float(np.sum(mags))
        if mag_sum > 1e-6:
            c_hz = float(np.sum(valid_freqs * mags) / mag_sum)
            c_norm = (math.log10(max(80.0, min(4500.0, c_hz))) - 1.903) / 1.75
            c_norm = max(0.0, min(1.0, c_norm))
            self.centroid = self.centroid * 0.72 + c_norm * 0.28

        # --- Motor Beats Pro 2 de alta precisión (~94 Hz / 10.6 ms, cero destellos fantasma) ---
        self._cooldown_sec = max(0.0, self._cooldown_sec - dt)

        flux = (
            max(0.0, sub_e - self._prev_sub) * 0.90
            + max(0.0, punch_e - self._prev_punch) * 0.60
            + max(0.0, mid_e - self._prev_mid) * 0.15
        )
        self._prev_sub, self._prev_punch, self._prev_mid = sub_e, punch_e, mid_e

        if rms < 0.0012:
            self._gate_open = False
            self.bp2_env *= 0.60 ** (dt * 45.0)
            if self.bp2_env < 0.02:
                self.bp2_env = 0.0
            self._bp3_pending_snare = False
            self._bp3_hold_kick = 0.0
            self.bp3_env *= 0.60 ** (dt * 45.0)
            self.bp3_snare_blend *= 0.70 ** (dt * 30.0)
            if self.bp3_env < 0.02:
                self.bp3_env = 0.0
            return

        if not self._gate_open:
            self._avg_e = self._avg_e * 0.93 + rhythm_e * 0.07
        else:
            self._avg_e = self._avg_e * 0.995 + rhythm_e * 0.005
        self._avg_flux = self._avg_flux * 0.93 + flux * 0.07

        sens = self.sensitivity  # 0.0 .. 1.0
        flux_mult = 2.40 - sens * 0.70
        scale_flux_min = self._song_scale * (0.18 - sens * 0.06)
        prom_mult = 1.28 - sens * 0.16
        scale_e_min = self._song_scale * (0.38 - sens * 0.12)

        if not self._gate_open:
            is_hit = (
                flux > max(self._avg_flux * flux_mult, scale_flux_min)
                and rhythm_e > max(self._avg_e * prom_mult, scale_e_min)
                and rhythm_e > 5e-4
            )
        else:
            # Mientras sostiene una cola de 808/bajo largo, solo re-dispara si entra un golpe nuevo fuerte real
            is_hit = (
                flux > max(self._avg_flux * (flux_mult + 0.40), self._song_scale * 0.24)
                and rhythm_e > self._smooth_e * 1.35
                and self._hold_sec > 0.14
            )

        if is_hit and self._cooldown_sec <= 0.0:
            self._gate_open = True
            self._hold_sec = 0.0
            self._below_cnt = 0
            self._note_peak = max(rhythm_e, self._song_scale * 0.70)
            # Sostiene toda la cola real del bajo (17% sobre el piso del valle) hasta que la nota corta de verdad
            self._rel_thresh = self._valley_floor + (self._note_peak - self._valley_floor) * 0.17
            self._cooldown_sec = 0.16

            self._beat_peak_scale = max(rhythm_e * 0.85, self._beat_peak_scale * 0.94 + rhythm_e * 0.06)
            hit_pwr = min(1.0, max(0.88, rhythm_e / max(1e-4, self._beat_peak_scale * 0.92)))
            self.bp2_env = max(self.bp2_env, hit_pwr)
            self.bp2_beat_id += 1
        elif self._gate_open:
            self._hold_sec += dt
            if rhythm_e > self._note_peak:
                self._note_peak = rhythm_e
                self._rel_thresh = self._valley_floor + (self._note_peak - self._valley_floor) * 0.17

            # Anti-rebote de 3 saltos (~32 ms) para que un cruce de fase entre el bombo y la cola 808 no corte la nota
            if rhythm_e < self._rel_thresh and self._hold_sec >= 0.055:
                self._below_cnt += 1
            else:
                self._below_cnt = 0

            if self._below_cnt < 3 and self._hold_sec < 2.4:
                span = max(1e-4, self._note_peak - self._valley_floor)
                norm_h = max(0.0, min(1.0, (rhythm_e - self._valley_floor) / span))
                target_env = 0.38 + 0.62 * (norm_h ** 0.65)
                self.bp2_env += (target_env - self.bp2_env) * (0.55 if target_env > self.bp2_env else 0.22)
            else:
                self._gate_open = False

        if not self._gate_open:
            # Sin destellos fantasma de agudos/hi-hats suaves: oscuridad limpia (0%) apenas termina la nota
            rel_rate = 0.62 if self._hold_sec < 0.14 else 0.74
            self.bp2_env *= rel_rate ** (dt * 30.0)
            if self.bp2_env < 0.025:
                self.bp2_env = 0.0

        # --- Motor Beats Pro 3 (100% Sub-Grave puro 35-105 Hz: cero detección de voz) ---
        kp_low = float(np.sqrt(np.mean(fft_mag[bp3_kick_mask] ** 2))) if np.any(bp3_kick_mask) else 0.0
        self._update_bp3(kp_low, 0.0, 0.0, dt)

    def _update_bp3(self, kp: float, ce: float, flatness: float, dt: float):
        self._bp3_time += dt
        self._bp3_cd_kick = max(0.0, self._bp3_cd_kick - dt)
        self._bp3_cd_snare = max(0.0, self._bp3_cd_snare - dt)

        # 1) Resta el bajo continuo para aislar el impacto seco del Bombo (35-105 Hz + pegada 105-195 Hz, inmune a voz)
        if kp < self._bp3_bass_pad:
            self._bp3_bass_pad = self._bp3_bass_pad * 0.78 + kp * 0.22
        else:
            self._bp3_bass_pad = self._bp3_bass_pad * 0.980 + kp * 0.020
        kp_exc = max(0.0, kp - self._bp3_bass_pad)
        kp_flux = max(0.0, kp - self._bp3_prev_kp)
        c_flux = max(0.0, ce - self._bp3_prev_ce)
        self._bp3_prev_kp, self._bp3_prev_ce = kp, ce

        self._bp3_avg_kp_exc = self._bp3_avg_kp_exc * 0.94 + kp_exc * 0.06
        self._bp3_avg_kp_flux = self._bp3_avg_kp_flux * 0.94 + kp_flux * 0.06
        self._bp3_avg_ce = self._bp3_avg_ce * 0.94 + ce * 0.06
        self._bp3_avg_c_flux = self._bp3_avg_c_flux * 0.94 + c_flux * 0.06

        if kp_exc > self._bp3_kp_scale:
            self._bp3_kp_scale = self._bp3_kp_scale * 0.82 + kp_exc * 0.18
        else:
            self._bp3_kp_scale = self._bp3_kp_scale * 0.996 + kp_exc * 0.004

        if flatness >= 0.52:
            if c_flux > self._bp3_c_scale:
                self._bp3_c_scale = self._bp3_c_scale * 0.82 + c_flux * 0.18
            else:
                self._bp3_c_scale = self._bp3_c_scale * 0.996 + c_flux * 0.004
        else:
            self._bp3_c_scale *= 0.998

        # 2) Rejilla rítmica PLL (auto-BPM)
        sens = self.sensitivity
        sens_scale = 1.16 - sens * 0.32
        grid_mult = 1.0
        if self._bp3_last_hit_t > 0.0:
            elapsed = self._bp3_time - self._bp3_last_hit_t
            half_b = self._bp3_beat_period * 0.5
            rem = abs(elapsed - round(elapsed / half_b) * half_b) / max(0.15, half_b)
            if rem < 0.22:
                grid_mult = 0.86
            elif elapsed < self._bp3_beat_period * 0.36:
                grid_mult = 1.32

        eff_mult = grid_mult * sens_scale

        is_kick = (
            kp_flux > max(self._bp3_avg_kp_flux * 1.45, self._bp3_kp_scale * 0.10) * eff_mult
            and kp_exc > max(self._bp3_avg_kp_exc * 1.25, self._bp3_kp_scale * 0.18) * eff_mult
            and kp_exc > 2.5e-4
            and self._bp3_cd_kick <= 0.0
        )

        # 3) Seguimiento real de subida y bajada del sub-grave (cero voz, sigue exactamente la duración de cada nota)
        target_env = min(1.0, max(0.0, kp_exc / max(1e-4, self._bp3_kp_scale * 0.85)))
        if target_env < 0.08:
            target_env = 0.0

        if is_kick:
            if self._bp3_last_hit_t > 0.0:
                ioi = self._bp3_time - self._bp3_last_hit_t
                cand_p = ioi if 0.30 <= ioi <= 0.75 else (ioi * 0.5 if 0.62 <= ioi <= 1.50 else None)
                if cand_p is not None:
                    self._bp3_beat_period = max(0.30, min(0.80, self._bp3_beat_period * 0.82 + cand_p * 0.18))
            self._bp3_last_hit_t = self._bp3_time
            self._bp3_cd_kick = 0.18
            self._bp3_last_is_snare = False
            self.bp3_snare_blend = 0.0
            self.bp3_kick_id += 1
            # Sube al instante acompañando la fuerza real del golpe/bajo
            self.bp3_env = max(self.bp3_env, max(0.45, target_env))
        else:
            # Sigue la subida y bajada real del sonido que activó la luz
            if target_env > self.bp3_env:
                self.bp3_env += (target_env - self.bp3_env) * 0.65
            else:
                self.bp3_env += (target_env - self.bp3_env) * 0.28
            self.bp3_snare_blend *= math.exp(-dt / 0.095)
            if self.bp3_env < 0.03:
                self.bp3_env = 0.0
                self.bp3_snare_blend = 0.0

    def _loop_app(self, stop_ev: threading.Event):
        """Captura PCM real a 48 kHz (saltos de 512 muestras = 10.67 ms) exclusivamente de la app elegida."""
        hop = 512
        fft_size = 2048
        rate = 48000
        dt = hop / float(rate)
        masks = self._build_fft_masks(fft_size, rate)
        ring = np.zeros(fft_size, dtype=np.float32)
        no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        target_app = self.target_app

        while not stop_ev.is_set():
            pid = find_target_pid_for_app(target_app)
            if not pid or not os.path.exists(PROC_AUDIO_EXE):
                self.audio_level *= 0.8
                self.sub_bass_level *= 0.8
                self.bass_level *= 0.8
                self.bp2_env *= 0.8
                stop_ev.wait(0.3)
                continue

            proc = None
            try:
                proc = subprocess.Popen(
                    [PROC_AUDIO_EXE, str(pid)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                    creationflags=no_win,
                )
                if stop_ev.is_set():
                    self._kill_proc(proc)
                    break
                self._proc = proc
                ring.fill(0.0)
                byte_count = hop * 4
                hops_read = 0
                while not stop_ev.is_set():
                    raw = proc.stdout.read(byte_count) if proc.stdout else b""
                    if len(raw) < byte_count:
                        break
                    samples = np.frombuffer(raw, dtype=np.float32)
                    ring[:-hop] = ring[hop:]
                    ring[-hop:] = samples
                    hops_read += 1
                    if hops_read >= 4:
                        self._analyze_ring(ring, samples, dt, masks)
            except Exception:
                stop_ev.wait(0.25)
            finally:
                self._kill_proc(proc)
                if self._proc is proc:
                    self._proc = None

    def _loop_system(self, stop_ev: threading.Event):
        pa = None
        stream = None
        try:
            pa = pyaudio.PyAudio()
            wasapi_info = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
            default_speakers = pa.get_device_info_by_index(wasapi_info["defaultOutputDevice"])
            loopback_dev = None
            if default_speakers.get("isLoopbackDevice"):
                loopback_dev = default_speakers
            else:
                for loopback in pa.get_loopback_device_info_generator():
                    if default_speakers["name"] in loopback["name"]:
                        loopback_dev = loopback
                        break
            if loopback_dev is None:
                return
            default_speakers = loopback_dev

            rate = int(default_speakers["defaultSampleRate"])
            channels = int(default_speakers["maxInputChannels"])
            hop = 512
            fft_size = 2048
            dt = hop / float(rate)

            stream = pa.open(
                format=pyaudio.paFloat32,
                channels=channels,
                rate=rate,
                frames_per_buffer=hop,
                input=True,
                input_device_index=default_speakers["index"],
            )

            masks = self._build_fft_masks(fft_size, rate)
            ring = np.zeros(fft_size, dtype=np.float32)
            hops_read = 0

            while not stop_ev.is_set():
                try:
                    raw = stream.read(hop, exception_on_overflow=False)
                except Exception:
                    time.sleep(0.01)
                    continue
                samples = np.frombuffer(raw, dtype=np.float32)
                if channels > 1:
                    samples = samples.reshape(-1, channels).mean(axis=1)
                if len(samples) != hop:
                    continue
                ring[:-hop] = ring[hop:]
                ring[-hop:] = samples
                hops_read += 1
                if hops_read >= 4:
                    self._analyze_ring(ring, samples, dt, masks)
        except Exception:
            pass
        finally:
            try:
                if stream:
                    stream.stop_stream()
                    stream.close()
            except Exception:
                pass
            try:
                if pa:
                    pa.terminate()
            except Exception:
                pass


class BLEController:
    """Maneja la conexión BLE en un hilo asyncio dedicado para no bloquear la interfaz."""

    def __init__(self, mac: str, on_status=None):
        self.mac = mac
        self.on_status = on_status
        self.client: BleakClient | None = None
        self.connected = False
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run_loop, daemon=True)
        self.thread.start()
        self._lock = asyncio.Lock()

    def _run_loop(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def _emit(self, text: str, connected: bool | None = None):
        if connected is not None:
            self.connected = connected
        if self.on_status:
            self.on_status(text, self.connected)

    def connect(self, mac: str | None = None):
        if mac:
            self.mac = mac
        asyncio.run_coroutine_threadsafe(self._connect_async(), self.loop)

    async def _connect_async(self):
        async with self._lock:
            if self.client and self.client.is_connected:
                self._emit("Conectado a BJ_LED", True)
                return
            self._emit("Conectando a BJ_LED...", False)
            try:
                self.client = BleakClient(self.mac, disconnected_callback=self._on_disconnect)
                await self.client.connect(timeout=10.0)
                if self.client.is_connected:
                    self._emit(f"Conectado ({self.mac})", True)
                else:
                    self._emit("No se pudo conectar", False)
            except Exception as e:
                self._emit(f"Error al conectar: {e}", False)

    def _on_disconnect(self, _client):
        self._emit("Desconectado", False)

    def disconnect(self):
        asyncio.run_coroutine_threadsafe(self._disconnect_async(), self.loop)

    async def _disconnect_async(self):
        async with self._lock:
            if self.client:
                try:
                    await self.client.disconnect()
                except Exception:
                    pass
                self.client = None
            self._emit("Desconectado", False)

    def send_power(self, on: bool):
        pkt = bytes([0x69, 0x96, 0x02, 0x01, 0x01 if on else 0x00])
        asyncio.run_coroutine_threadsafe(self._write(pkt), self.loop)

    def send_rgb(self, r: int, g: int, b: int):
        r = max(0, min(255, int(r)))
        g = max(0, min(255, int(g)))
        b = max(0, min(255, int(b)))
        pkt = bytes([0x69, 0x96, 0x05, 0x02, r, g, b, 0xFF])
        asyncio.run_coroutine_threadsafe(self._write(pkt), self.loop)

    async def _write(self, pkt: bytes):
        if not self.client or not self.client.is_connected:
            return
        try:
            await self.client.write_gatt_char(CHAR_UUID, pkt, response=False)
        except Exception:
            pass

    def shutdown(self):
        try:
            fut = asyncio.run_coroutine_threadsafe(self._disconnect_async(), self.loop)
            fut.result(timeout=2.0)
        except Exception:
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)


class LEDPanelApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("FrecuencyRGBEffect — Iván Maldonado")
        self.root.geometry("680x820")
        self.root.minsize(620, 740)
        self.root.configure(bg="#12141a")

        self.colors: list[str] = ["#ff0055", "#00ccff", "#8800ff"]
        self.effect_running = False
        self.effect_thread: threading.Thread | None = None
        self.stop_event = threading.Event()
        self._last_live_send = 0.0
        self._updating_sliders = False
        self.is_hidden = False
        self.tray_icon = None
        self._last_sent_rgb = None

        self._load_config()
        self.ble = BLEController(DEFAULT_MAC, on_status=self._on_ble_status)
        self.audio = SystemAudioAnalyzer()

        self._build_ui()
        self._refresh_swatches()
        self.root.protocol("WM_DELETE_WINDOW", self._hide_to_tray)

        # Auto-conectar al abrir
        self.root.after(300, self.ble.connect)

    def _load_config(self):
        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data.get("colors"), list) and data["colors"]:
                    self.colors = data["colors"]
            except Exception:
                pass

    def _save_config(self):
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump({"colors": self.colors}, f, indent=2)
        except Exception:
            pass

    def _build_ui(self):
        bg = "#12141a"
        card = "#1c1f29"
        fg = "#f0f2f5"
        muted = "#9aa0b0"
        accent = "#5865f2"

        style = ttk.Style()
        style.theme_use("clam")
        style.configure("TCombobox", fieldbackground="#252936", background="#252936", foreground=fg)

        # --- Header / Conexión ---
        top = tk.Frame(self.root, bg=card, padx=16, pady=10)
        top.pack(fill="x", padx=14, pady=(12, 6))

        title_row = tk.Frame(top, bg=card)
        title_row.pack(fill="x")
        tk.Label(
            title_row, text="FrecuencyRGBEffect", font=("Segoe UI", 14, "bold"), bg=card, fg=fg
        ).pack(side="left")

        self.status_dot = tk.Label(title_row, text="●", font=("Segoe UI", 12), bg=card, fg="#ffaa00")
        self.status_dot.pack(side="left", padx=(12, 4))
        self.status_label = tk.Label(
            title_row, text="Iniciando...", font=("Segoe UI", 9), bg=card, fg=muted
        )
        self.status_label.pack(side="left")

        btn_row = tk.Frame(title_row, bg=card)
        btn_row.pack(side="right")

        self.btn_connect = tk.Button(
            btn_row, text="Conectar", command=self._toggle_connect,
            bg=accent, fg="white", relief="flat", font=("Segoe UI", 9, "bold"), padx=10, pady=3, cursor="hand2"
        )
        self.btn_connect.pack(side="left", padx=(0, 6))

        tk.Button(
            btn_row, text="Encender", command=lambda: self.ble.send_power(True),
            bg="#26a65b", fg="white", relief="flat", font=("Segoe UI", 9, "bold"), padx=10, pady=3, cursor="hand2"
        ).pack(side="left", padx=(0, 4))

        tk.Button(
            btn_row, text="Apagar", command=self._turn_off,
            bg="#d63031", fg="white", relief="flat", font=("Segoe UI", 9, "bold"), padx=10, pady=3, cursor="hand2"
        ).pack(side="left", padx=(0, 4))

        tk.Button(
            btn_row, text="2do plano", command=self._hide_to_tray,
            bg="#323748", fg="#f0f2f5", relief="flat", font=("Segoe UI", 9), padx=10, pady=3, cursor="hand2"
        ).pack(side="left")

        # --- Vista previa en vivo ---
        self.preview_bar = tk.Frame(self.root, bg="#ff0055", height=24)
        self.preview_bar.pack(fill="x", padx=14, pady=(0, 6))
        self.preview_label = tk.Label(
            self.preview_bar, text="Vista previa del color actual", bg="#ff0055", fg="white",
            font=("Segoe UI", 9, "bold")
        )
        self.preview_label.place(relx=0.5, rely=0.5, anchor="center")

        # --- Selector de color EN VIVO (testeo físico inmediato) ---
        live_card = tk.Frame(self.root, bg=card, padx=16, pady=10)
        live_card.pack(fill="x", padx=14, pady=5)

        live_hdr = tk.Frame(live_card, bg=card)
        live_hdr.pack(fill="x")
        tk.Label(
            live_hdr, text="Paleta en vivo (tocá o arrastrá para probar en las luces al instante)",
            font=("Segoe UI", 10, "bold"), bg=card, fg=fg
        ).pack(side="left")

        tk.Button(
            live_hdr, text="+ Agregar a mi paleta", command=self._add_live_color,
            bg="#26a65b", fg="white", relief="flat", font=("Segoe UI", 9, "bold"), padx=10, pady=3, cursor="hand2"
        ).pack(side="right")

        # Canvas de espectro 2D (Eje X: Matiz / Hue, Eje Y: Saturación / Blanco arriba -> Puro medio -> Oscuro abajo)
        self.spec_w = 620
        self.spec_h = 110
        self.spec_canvas = tk.Canvas(
            live_card, width=self.spec_w, height=self.spec_h,
            bg="#000000", highlightthickness=1, highlightbackground="#323748", cursor="crosshair"
        )
        self.spec_canvas.pack(fill="x", pady=(8, 8))
        self._draw_spectrum()
        self.spec_cursor = self.spec_canvas.create_oval(-10, -10, -10, -10, outline="white", width=2)
        self.spec_canvas.bind("<Button-1>", self._on_spectrum_pick)
        self.spec_canvas.bind("<B1-Motion>", self._on_spectrum_pick)

        # Sliders RGB exactos en tiempo real
        sliders_frame = tk.Frame(live_card, bg=card)
        sliders_frame.pack(fill="x")

        self.r_var = tk.IntVar(value=255)
        self.g_var = tk.IntVar(value=0)
        self.b_var = tk.IntVar(value=85)

        for label_txt, var, col in [
            ("R", self.r_var, "#ff4d4d"),
            ("G", self.g_var, "#2ecc71"),
            ("B", self.b_var, "#3498db"),
        ]:
            row = tk.Frame(sliders_frame, bg=card)
            row.pack(fill="x", pady=1)
            tk.Label(row, text=label_txt, font=("Segoe UI", 9, "bold"), bg=card, fg=col, width=2).pack(side="left")
            val_lbl = tk.Label(row, textvariable=var, font=("Segoe UI", 9), bg=card, fg=fg, width=4)
            val_lbl.pack(side="right")
            tk.Scale(
                row, from_=0, to=255, orient="horizontal", variable=var,
                command=self._on_rgb_slider,
                bg=card, fg=fg, troughcolor="#282c3a", activebackground=col,
                highlightthickness=0, showvalue=False
            ).pack(side="left", fill="x", expand=True, padx=6)

        # --- Paleta de colores del efecto ---
        pal_card = tk.Frame(self.root, bg=card, padx=16, pady=10)
        pal_card.pack(fill="x", padx=14, pady=5)

        pal_hdr = tk.Frame(pal_card, bg=card)
        pal_hdr.pack(fill="x")
        tk.Label(
            pal_hdr, text="Tus colores (orden del efecto)", font=("Segoe UI", 10, "bold"), bg=card, fg=fg
        ).pack(side="left")

        tk.Button(
            pal_hdr, text="+ Selector clásico", command=self._add_color,
            bg="#282c3a", fg=fg, relief="flat", font=("Segoe UI", 8), padx=8, pady=3, cursor="hand2"
        ).pack(side="right")

        self.swatches_frame = tk.Frame(pal_card, bg=card)
        self.swatches_frame.pack(fill="x", pady=(8, 4))

        pal_actions = tk.Frame(pal_card, bg=card)
        pal_actions.pack(fill="x", pady=(4, 0))
        tk.Label(
            pal_actions, text="Presets rápidos:", font=("Segoe UI", 9), bg=card, fg=muted
        ).pack(side="left", padx=(0, 6))

        for name in PRESETS:
            tk.Button(
                pal_actions, text=name, command=lambda n=name: self._apply_preset(n),
                bg="#282c3a", fg=fg, relief="flat", font=("Segoe UI", 8), padx=8, pady=3, cursor="hand2"
            ).pack(side="left", padx=2)

        # --- Configuración del efecto ---
        fx_card = tk.Frame(self.root, bg=card, padx=16, pady=10)
        fx_card.pack(fill="x", padx=14, pady=5)

        fx_top = tk.Frame(fx_card, bg=card)
        fx_top.pack(fill="x", pady=(0, 8))
        tk.Label(
            fx_top, text="Modo de efecto:", font=("Segoe UI", 10, "bold"), bg=card, fg=fg
        ).pack(side="left", padx=(0, 10))

        self.effect_var = tk.StringVar(value="Fade suave")
        effects = [
            "Fade suave",
            "Respiración (Breathing)",
            "Salto (Jump)",
            "Pulso rápido (Strobe)",
            "Color fijo (1er color)",
            "Respiración Musical (Audio interno)",
            "Música — Beats (Audio interno)",
            "Música — Beats Pro (Graves + Flux)",
            "Música — Beats Pro 2 (Duración Musical)",
            "Música — Beats Pro 3 (Ritmo Studio)",
            "Música — Beats Invertido (Audio interno)",
            "Música — 3 Bandas (Graves/Medios/Agudos)",
            "Música — Melodía (Tono → Color)",
            "Música — Drop & Chill (Estribillos)",
            "Música — Ecualizador (VU Meter)",
        ]
        self.effect_combo = ttk.Combobox(
            fx_top, textvariable=self.effect_var, values=effects, state="readonly", width=32, font=("Segoe UI", 10)
        )
        self.effect_combo.pack(side="left")

        # Selector de fuente de audio (Todo el sistema o app específica ej. Spotify.exe)
        aud_row = tk.Frame(fx_card, bg=card)
        aud_row.pack(fill="x", pady=(0, 8))
        tk.Label(
            aud_row, text="Audio de:", font=("Segoe UI", 9, "bold"), bg=card, fg=fg, width=10, anchor="w"
        ).pack(side="left")
        self.audio_app_var = tk.StringVar(value="Todo el sistema")
        self.audio_combo = ttk.Combobox(
            aud_row, textvariable=self.audio_app_var, values=list_audio_apps(),
            state="readonly", width=26, font=("Segoe UI", 9)
        )
        self.audio_combo.pack(side="left", padx=(0, 6))
        self.audio_combo.bind("<<ComboboxSelected>>", lambda _e: self.audio.set_target_app(self.audio_app_var.get()))
        tk.Button(
            aud_row, text="↻ Actualizar apps", command=self._refresh_audio_apps,
            bg="#282c3a", fg=fg, relief="flat", font=("Segoe UI", 8), padx=8, pady=3, cursor="hand2"
        ).pack(side="left")

        # Velocidad
        spd_row = tk.Frame(fx_card, bg=card)
        spd_row.pack(fill="x", pady=2)
        tk.Label(spd_row, text="Velocidad:", font=("Segoe UI", 9), bg=card, fg=fg, width=10, anchor="w").pack(side="left")
        self.speed_var = tk.DoubleVar(value=45.0)
        self.speed_val_lbl = tk.Label(spd_row, text="45%", font=("Segoe UI", 9), bg=card, fg=muted, width=5)
        self.speed_val_lbl.pack(side="right")
        tk.Scale(
            spd_row, from_=1, to=100, orient="horizontal", variable=self.speed_var,
            command=lambda v: self.speed_val_lbl.config(text=f"{int(float(v))}%"),
            bg=card, fg=fg, troughcolor="#282c3a", highlightthickness=0, showvalue=False
        ).pack(side="left", fill="x", expand=True, padx=6)

        # Brillo
        bri_row = tk.Frame(fx_card, bg=card)
        bri_row.pack(fill="x", pady=2)
        tk.Label(bri_row, text="Brillo:", font=("Segoe UI", 9), bg=card, fg=fg, width=10, anchor="w").pack(side="left")
        self.bright_var = tk.DoubleVar(value=100.0)
        self.bright_val_lbl = tk.Label(bri_row, text="100%", font=("Segoe UI", 9), bg=card, fg=muted, width=5)
        self.bright_val_lbl.pack(side="right")
        tk.Scale(
            bri_row, from_=5, to=100, orient="horizontal", variable=self.bright_var,
            command=lambda v: self.bright_val_lbl.config(text=f"{int(float(v))}%"),
            bg=card, fg=fg, troughcolor="#282c3a", highlightthickness=0, showvalue=False
        ).pack(side="left", fill="x", expand=True, padx=6)

        # --- Botón principal Iniciar / Detener ---
        ctrl_frame = tk.Frame(self.root, bg=bg)
        ctrl_frame.pack(fill="x", padx=14, pady=(8, 10))

        self.btn_play = tk.Button(
            ctrl_frame, text="▶  INICIAR EFECTO", command=self._toggle_effect,
            bg="#26a65b", fg="white", relief="flat", font=("Segoe UI", 11, "bold"), pady=8, cursor="hand2"
        )
        self.btn_play.pack(fill="x")

    def _draw_spectrum(self):
        """Dibuja una imagen PhotoImage suave del espectro HSV en el canvas."""
        w, h = self.spec_w, self.spec_h
        img = tk.PhotoImage(width=w, height=h)
        rows = []
        for y in range(h):
            ny = y / max(1, h - 1)
            # Arriba (ny=0): pastel/blanco (S=0.15, V=1.0), Medio (ny=0.5): puro (S=1.0, V=1.0), Abajo (ny=1.0): oscuro (S=1.0, V=0.15)
            if ny <= 0.5:
                s = 0.1 + (ny / 0.5) * 0.9
                v = 1.0
            else:
                s = 1.0
                v = 1.0 - ((ny - 0.5) / 0.5) * 0.85

            row_colors = []
            # Paso de 2px horizontal para construirlo en milisegundos
            for x in range(0, w, 2):
                hue = x / max(1, w - 1)
                r, g, b = colorsys.hsv_to_rgb(hue, s, v)
                hx = f"#{int(r * 255):02x}{int(g * 255):02x}{int(b * 255):02x}"
                row_colors.append(hx)
                row_colors.append(hx)
            rows.append("{" + " ".join(row_colors[:w]) + "}")
        img.put(" ".join(rows))
        self._spec_img = img
        self.spec_canvas.create_image(0, 0, anchor="nw", image=self._spec_img)

    def _on_spectrum_pick(self, event):
        w = max(1, self.spec_canvas.winfo_width())
        h = max(1, self.spec_canvas.winfo_height())
        x = max(0, min(w - 1, event.x))
        y = max(0, min(h - 1, event.y))

        self.spec_canvas.coords(self.spec_cursor, x - 6, y - 6, x + 6, y + 6)

        hue = x / max(1, w - 1)
        ny = y / max(1, h - 1)
        if ny <= 0.5:
            s = 0.1 + (ny / 0.5) * 0.9
            v = 1.0
        else:
            s = 1.0
            v = 1.0 - ((ny - 0.5) / 0.5) * 0.85

        r, g, b = colorsys.hsv_to_rgb(hue, s, v)
        r_i, g_i, b_i = int(r * 255), int(g * 255), int(b * 255)

        self._updating_sliders = True
        self.r_var.set(r_i)
        self.g_var.set(g_i)
        self.b_var.set(b_i)
        self._updating_sliders = False

        self._send_live_rgb(r_i, g_i, b_i)

    def _on_rgb_slider(self, _val=None):
        if self._updating_sliders:
            return
        self._send_live_rgb(self.r_var.get(), self.g_var.get(), self.b_var.get())

    def _send_live_rgb(self, r: int, g: int, b: int):
        # Si hay un efecto corriendo, lo pausamos para que puedas ver el color exacto que estás testeando
        if self.effect_running:
            self._stop_effect()

        bri = self.bright_var.get() / 100.0
        r_out, g_out, b_out = int(r * bri), int(g * bri), int(b * bri)
        self._update_preview(r_out, g_out, b_out)

        now = time.perf_counter()
        if now - self._last_live_send >= 0.035:  # ~28 FPS máx para BLE fluido
            self._last_live_send = now
            self.ble.send_rgb(r_out, g_out, b_out)

    def _add_live_color(self):
        if len(self.colors) >= 8:
            messagebox.showinfo("Límite", "Podés agregar hasta 8 colores en la paleta.")
            return
        hx = rgb_to_hex(self.r_var.get(), self.g_var.get(), self.b_var.get())
        self.colors.append(hx)
        self._save_config()
        self._refresh_swatches()

    def _refresh_audio_apps(self):
        apps = list_audio_apps()
        self.audio_combo["values"] = apps
        if self.audio_app_var.get() not in apps:
            self.audio_app_var.set("Todo el sistema")
            self.audio.set_target_app("Todo el sistema")

    def _on_ble_status(self, text: str, connected: bool):
        def update():
            self.status_label.config(text=text)
            if connected:
                self.status_dot.config(fg="#2ecc71")
                self.btn_connect.config(text="Desconectar", bg="#4b5263")
            else:
                self.status_dot.config(fg="#e74c3c" if "Error" in text or "Desconectado" in text else "#f1c40f")
                self.btn_connect.config(text="Conectar", bg="#5865f2")
        self.root.after(0, update)

    def _toggle_connect(self):
        if self.ble.connected:
            self._stop_effect()
            self.ble.disconnect()
        else:
            self.ble.connect()

    def _turn_off(self):
        self._stop_effect()
        self.ble.send_power(False)
        self._update_preview(0, 0, 0)

    def _refresh_swatches(self):
        for w in self.swatches_frame.winfo_children():
            w.destroy()

        if not self.colors:
            tk.Label(
                self.swatches_frame, text="Agregá al menos 1 color para empezar",
                bg="#1c1f29", fg="#9aa0b0", font=("Segoe UI", 9, "italic")
            ).pack(pady=10)
            return

        for i, hex_c in enumerate(self.colors):
            cell = tk.Frame(self.swatches_frame, bg="#252936", padx=4, pady=4)
            cell.pack(side="left", padx=4, pady=3)

            swatch = tk.Label(cell, bg=hex_c, width=6, height=2, cursor="hand2", relief="flat")
            swatch.pack()
            swatch.bind("<Button-1>", lambda _e, c=hex_c: self._preview_single(c))
            swatch.bind("<Button-3>", lambda _e, idx=i: self._remove_color(idx))

            btns = tk.Frame(cell, bg="#252936")
            btns.pack(fill="x", pady=(3, 0))
            tk.Button(
                btns, text="✎", command=lambda idx=i: self._edit_color(idx),
                bg="#323748", fg="white", relief="flat", font=("Segoe UI", 8), width=2, cursor="hand2"
            ).pack(side="left", padx=1)
            tk.Button(
                btns, text="✕", command=lambda idx=i: self._remove_color(idx),
                bg="#5c2626", fg="white", relief="flat", font=("Segoe UI", 8), width=2, cursor="hand2"
            ).pack(side="right", padx=1)

    def _preview_single(self, hex_c: str):
        r, g, b = hex_to_rgb(hex_c)
        self._updating_sliders = True
        self.r_var.set(r)
        self.g_var.set(g)
        self.b_var.set(b)
        self._updating_sliders = False
        self._last_live_send = 0.0
        self._send_live_rgb(r, g, b)

    def _add_color(self):
        if len(self.colors) >= 8:
            messagebox.showinfo("Límite", "Podés agregar hasta 8 colores en la paleta.")
            return
        color = colorchooser.askcolor(title="Elegí un color")[1]
        if color:
            self.colors.append(color)
            self._save_config()
            self._refresh_swatches()

    def _edit_color(self, idx: int):
        color = colorchooser.askcolor(color=self.colors[idx], title="Cambiar color")[1]
        if color:
            self.colors[idx] = color
            self._save_config()
            self._refresh_swatches()

    def _remove_color(self, idx: int):
        if len(self.colors) <= 1:
            return
        self.colors.pop(idx)
        self._save_config()
        self._refresh_swatches()

    def _apply_preset(self, name: str):
        self.colors = list(PRESETS[name])
        self._save_config()
        self._refresh_swatches()

    def _update_preview(self, r: int, g: int, b: int):
        if self.is_hidden:
            return
        hex_c = rgb_to_hex(r, g, b)
        lum = 0.299 * r + 0.587 * g + 0.114 * b
        fg = "#111111" if lum > 150 else "#ffffff"

        def upd():
            self.preview_bar.config(bg=hex_c)
            self.preview_label.config(bg=hex_c, fg=fg, text=f"RGB({r}, {g}, {b})  •  {hex_c.upper()}")
        self.root.after(0, upd)

    def _toggle_effect(self):
        if self.effect_running:
            self._stop_effect()
        else:
            self._start_effect()

    def _start_effect(self):
        if not self.colors:
            return
        if not self.ble.connected:
            self.ble.connect()
        self.ble.send_power(True)
        self.stop_event.clear()
        self.effect_running = True
        self.btn_play.config(text="⏹  DETENER EFECTO", bg="#d63031")
        self.effect_thread = threading.Thread(target=self._effect_loop, daemon=True)
        self.effect_thread.start()

    def _stop_effect(self):
        self.stop_event.set()
        self.effect_running = False
        self.audio.stop()
        self.btn_play.config(text="▶  INICIAR EFECTO", bg="#26a65b")

    def _effect_loop(self):
        t_phase = 0.0
        last_time = time.perf_counter()
        fps = 33.0
        frame_dt = 1.0 / fps
        music_idx = 0
        last_bp2_beat_id = self.audio.bp2_beat_id
        last_bp3_kick_id = self.audio.bp3_kick_id
        beat_cooldown = 0.0
        hat_cooldown = 0.0
        bass_avg = 0.05
        high_avg = 0.04
        beat_env = 0.10
        beat_inv_env = 1.0
        prev_bass = 0.0
        bass_flux_avg = 0.02
        smooth_breath = 0.12
        breath_color_phase = 0.0
        long_energy_avg = 0.15
        drop_env = 0.35
        melody_pos = 0.0
        eq_level = 0.05
        eq_fall_vel = 0.0
        eq_peak_auto = 0.25
        eq_floor_auto = 0.05

        while not self.stop_event.is_set():
            now = time.perf_counter()
            dt = now - last_time
            last_time = now

            palette = [hex_to_rgb(c) for c in self.colors]
            if not palette:
                time.sleep(0.1)
                continue

            mode = self.effect_var.get()
            speed_pct = self.speed_var.get()
            self.audio.sensitivity = speed_pct / 100.0
            if "Audio interno" in mode or "Música —" in mode:
                if not self.audio.running:
                    self.audio.start()
                    last_bp2_beat_id = self.audio.bp2_beat_id
                    last_bp3_kick_id = self.audio.bp3_kick_id
            elif self.audio.running:
                self.audio.stop()

            cycles_per_sec = 0.05 + (speed_pct / 100.0) ** 1.7 * 2.2
            t_phase += dt * cycles_per_sec

            bri = self.bright_var.get() / 100.0
            n = len(palette)

            if mode == "Color fijo (1er color)" or (n == 1 and mode == "Fade suave"):
                r, g, b = palette[0]
            elif mode == "Fade suave":
                pos = t_phase % n
                i0 = int(pos) % n
                i1 = (i0 + 1) % n
                frac = pos - int(pos)
                smooth = 0.5 - 0.5 * math.cos(frac * math.pi)
                r, g, b = lerp_color_accurate(palette[i0], palette[i1], smooth)
            elif mode == "Respiración (Breathing)":
                pos = t_phase % n
                i0 = int(pos) % n
                frac = pos - int(pos)
                # Curva perceptual gamma para que al bajar la intensidad mantenga el tono exacto
                wave = (0.5 - 0.5 * math.cos(frac * 2.0 * math.pi)) ** 2.0
                r, g, b = lerp_color_accurate((0, 0, 0), palette[i0], wave)
            elif mode == "Salto (Jump)":
                i0 = int(t_phase) % n
                r, g, b = palette[i0]
            elif mode == "Pulso rápido (Strobe)":
                pos = (t_phase * 2.5) % n
                i0 = int(pos) % n
                frac = pos - int(pos)
                on = frac < 0.35
                r, g, b = palette[i0] if on else (0, 0, 0)
            elif mode == "Respiración Musical (Audio interno)":
                sens = 0.6 + (speed_pct / 100.0) * 1.8
                target = max(0.08, min(1.0, (self.audio.audio_level * 0.6 + self.audio.bass_level * 0.5) * sens))
                alpha = 0.28 if target > smooth_breath else 0.10
                smooth_breath += (target - smooth_breath) * alpha
                breath_color_phase += dt * (0.08 + self.audio.bass_level * 0.65)
                if n == 1:
                    base_c = palette[0]
                else:
                    pos = breath_color_phase % n
                    i0 = int(pos) % n
                    i1 = (i0 + 1) % n
                    frac = pos - int(pos)
                    br, bg_, bb = lerp_color_accurate(palette[i0], palette[i1], frac)
                    base_c = (int(br), int(bg_), int(bb))
                r, g, b = lerp_color_accurate((0, 0, 0), base_c, smooth_breath ** 1.6)
            elif mode == "Música — Beats (Audio interno)":
                beat_cooldown = max(0.0, beat_cooldown - dt)
                hat_cooldown = max(0.0, hat_cooldown - dt)
                # Frecuencia pura de graves (sub-bajo 32-125 Hz + bajo 32-170 Hz) sin mezclar voces
                low_freq = self.audio.sub_bass_level * 0.65 + self.audio.bass_level * 0.35
                h_val = self.audio.high_level
                bass_avg = bass_avg * 0.93 + low_freq * 0.07
                high_avg = high_avg * 0.92 + h_val * 0.08

                sens_norm = speed_pct / 100.0
                ratio_thresh = 1.75 - sens_norm * 0.45  # 1.75x a 1.30x
                min_floor = 0.18 - sens_norm * 0.08

                # Peso frecuencial: cuanto más grave el sonido (menor centroide), mayor empuje de brillo (hasta 100%)
                freq_depth = 1.0 - self.audio.centroid * 0.38

                if low_freq > max(min_floor, bass_avg * ratio_thresh) and beat_cooldown <= 0.0:
                    # El pico de luz juega con la fuerza y profundidad de la frecuencia grave (75% a 100%)
                    hit_strength = min(1.0, low_freq / max(0.20, bass_avg * ratio_thresh))
                    beat_env = min(1.0, max(0.75, hit_strength * freq_depth + 0.25))
                    if n > 1:
                        music_idx = (music_idx + 1) % n
                    beat_cooldown = 0.25
                elif h_val > max(0.10, high_avg * 1.65) and hat_cooldown <= 0.0 and beat_env < 0.40:
                    # Agudos / Hi-Hat dan un brillo proporcional más suave (28% a 42%)
                    hat_boost = min(0.42, 0.26 + h_val * 0.20)
                    beat_env = max(beat_env, hat_boost)
                    hat_cooldown = 0.18
                else:
                    # Cae suavemente pero acompaña el sostén real de la frecuencia grave si sigue sonando un bajo profundo
                    sustain = min(0.62, (low_freq ** 1.4) * freq_depth * 0.75)
                    decayed = beat_env * (0.85 ** (dt * 22.0))
                    beat_env = max(0.05, decayed, sustain if beat_env > 0.25 else 0.05)
                r, g, b = lerp_color_accurate((0, 0, 0), palette[music_idx % n], beat_env ** 1.55)
            elif mode == "Música — Beats Pro (Graves + Flux)":
                # Detector por salto brusco de frecuencia grave (Flux) + intensidad guiada por espectro de frecuencia
                beat_cooldown = max(0.0, beat_cooldown - dt)
                hat_cooldown = max(0.0, hat_cooldown - dt)

                b_val = self.audio.sub_bass_level * 0.70 + self.audio.bass_level * 0.30
                h_val = self.audio.high_level
                bass_flux = max(0.0, b_val - prev_bass)
                prev_bass = b_val

                bass_avg = bass_avg * 0.94 + b_val * 0.06
                bass_flux_avg = bass_flux_avg * 0.92 + bass_flux * 0.08
                high_avg = high_avg * 0.93 + h_val * 0.07

                sens_norm = speed_pct / 100.0
                is_onset = bass_flux > max(0.065 - sens_norm * 0.025, bass_flux_avg * (2.4 - sens_norm * 0.65))
                is_loud_bass = b_val > max(0.18 - sens_norm * 0.07, bass_avg * (1.30 - sens_norm * 0.20))

                # El aumento de luz juega con la frecuencia: graves profundos -> 100%, medios -> 55%, agudos -> 35%
                freq_power = max(
                    b_val * 1.15,
                    self.audio.mid_level * 0.52,
                    h_val * 0.34,
                )
                freq_target = min(1.0, freq_power * (0.75 + sens_norm * 0.45))

                if is_onset and is_loud_bass and beat_cooldown <= 0.0:
                    beat_env = min(1.0, max(0.82, freq_target * 1.15))
                    if n > 1:
                        music_idx = (music_idx + 1) % n
                    beat_cooldown = 0.28
                elif freq_target > beat_env and b_val > bass_avg * 1.15:
                    # Sube suavemente siguiendo la onda de frecuencia grave
                    beat_env += (freq_target - beat_env) * 0.45
                elif h_val > max(0.13, high_avg * 1.80) and hat_cooldown <= 0.0 and beat_env < 0.38:
                    beat_env = max(beat_env, min(0.38, 0.22 + h_val * 0.22))
                    hat_cooldown = 0.22
                else:
                    beat_env = max(0.05, beat_env * (0.87 ** (dt * 22.0)))
                r, g, b = lerp_color_accurate((0, 0, 0), palette[music_idx % n], beat_env ** 1.55)
            elif mode == "Música — Beats Pro 2 (Duración Musical)":
                # Consume directamente la envolvente de ~94 Hz (10.6 ms) auto-calibrada a la canción actual
                cur_beat_id = self.audio.bp2_beat_id
                if cur_beat_id != last_bp2_beat_id:
                    last_bp2_beat_id = cur_beat_id
                    if n > 1:
                        music_idx = (music_idx + 1) % n
                env = self.audio.bp2_env
                r, g, b = lerp_color_accurate((0, 0, 0), palette[music_idx % n], env ** 1.65)
            elif mode == "Música — Beats Pro 3 (Ritmo Studio)":
                # Sincronización profesional de escenario: Bombo (100% + cambio de color) + Caja/Clap (74% + matiz) + PLL de BPM
                cur_kick_id = self.audio.bp3_kick_id
                if cur_kick_id != last_bp3_kick_id:
                    last_bp3_kick_id = cur_kick_id
                    if n > 1:
                        music_idx = (music_idx + 1) % n
                c_main = palette[music_idx % n]
                blend = self.audio.bp3_snare_blend
                if n > 1 and blend > 0.02:
                    c_next = palette[(music_idx + 1) % n]
                    cr, cg, cb = lerp_color_accurate(c_main, c_next, blend)
                    base_c = (int(cr), int(cg), int(cb))
                else:
                    base_c = c_main
                env = self.audio.bp3_env
                # Curva perceptual des-saturada (env ** 3.2 compensa gamma 2.2 para dejar aire oscuro limpio entre golpes)
                r, g, b = lerp_color_accurate((0, 0, 0), base_c, env ** 3.20)
            elif mode == "Música — Beats Invertido (Audio interno)":
                beat_cooldown = max(0.0, beat_cooldown - dt)
                b_val = self.audio.bass_level
                bass_avg = bass_avg * 0.92 + b_val * 0.08
                ratio_thresh = 1.65 - (speed_pct / 100.0) * 0.55
                min_floor = 0.12 - (speed_pct / 100.0) * 0.07
                if b_val > max(min_floor, bass_avg * ratio_thresh) and beat_cooldown <= 0.0:
                    beat_inv_env = 0.0  # Se apaga en el golpe del bajo
                    if n > 1:
                        music_idx = (music_idx + 1) % n
                    beat_cooldown = 0.24
                else:
                    # Vuelve a subir suavemente hasta 100% esperando el próximo bajo
                    beat_inv_env = min(1.0, 1.0 - (1.0 - beat_inv_env) * (0.86 ** (dt * 22.0)))
                r, g, b = lerp_color_accurate((0, 0, 0), palette[music_idx % n], beat_inv_env ** 1.5)
            elif mode == "Música — 3 Bandas (Graves/Medios/Agudos)":
                # Mezcla los 3 primeros colores de tu paleta según Graves, Medios y Agudos en tiempo real
                sens = 0.6 + (speed_pct / 100.0) * 1.6
                wb = min(1.0, self.audio.bass_level * sens)
                wm = min(1.0, self.audio.mid_level * sens)
                wh = min(1.0, self.audio.high_level * sens)
                c_bass = palette[0]
                c_mid = palette[1 % n]
                c_high = palette[2 % n]
                w_sum = wb + wm + wh
                if w_sum < 0.05:
                    r, g, b = lerp_color_accurate((0, 0, 0), c_bass, 0.10)
                else:
                    # Mezcla ponderada en espacio lineal (gamma 2.2)
                    g_val = 2.2
                    inv_g = 1.0 / g_val
                    energy = max(0.12, min(1.0, max(wb, wm, wh)))
                    out_c = []
                    for ch in range(3):
                        lin = (
                            wb * ((c_bass[ch] / 255.0) ** g_val)
                            + wm * ((c_mid[ch] / 255.0) ** g_val)
                            + wh * ((c_high[ch] / 255.0) ** g_val)
                        ) / w_sum
                        out_c.append(((max(0.0, lin) * (energy ** g_val)) ** inv_g) * 255.0)
                    r, g, b = out_c[0], out_c[1], out_c[2]
            elif mode == "Música — Melodía (Tono → Color)":
                # Desliza el color a lo largo de tu paleta según qué tan grave o aguda suena la canción
                sens = 0.6 + (speed_pct / 100.0) * 1.6
                target_pos = self.audio.centroid * max(0, n - 1)
                melody_pos += (target_pos - melody_pos) * 0.18
                if n == 1:
                    base_c = palette[0]
                else:
                    i0 = min(n - 2, int(melody_pos))
                    frac = max(0.0, min(1.0, melody_pos - i0))
                    mr, mg, mb = lerp_color_accurate(palette[i0], palette[i0 + 1], frac)
                    base_c = (int(mr), int(mg), int(mb))
                energy = max(0.14, min(1.0, (self.audio.audio_level * 0.7 + self.audio.mid_level * 0.4) * sens))
                smooth_breath += (energy - smooth_breath) * (0.25 if energy > smooth_breath else 0.12)
                r, g, b = lerp_color_accurate((0, 0, 0), base_c, smooth_breath ** 1.4)
            elif mode == "Música — Drop & Chill (Estribillos)":
                # Suave en partes tranquilas; cuando revienta el estribillo/drop sube al 100% y marca el ritmo
                sens = 0.6 + (speed_pct / 100.0) * 1.5
                cur_e = min(1.0, self.audio.audio_level * sens)
                long_energy_avg = long_energy_avg * 0.985 + cur_e * 0.015
                is_drop = cur_e > max(0.22, long_energy_avg * 1.25)
                if is_drop:
                    breath_color_phase += dt * (0.45 + self.audio.bass_level * 1.4)
                    target_lvl = max(0.55, min(1.0, 0.55 + self.audio.bass_level * 0.6 + self.audio.high_level * 0.35))
                    drop_env += (target_lvl - drop_env) * 0.35
                else:
                    breath_color_phase += dt * 0.12
                    target_lvl = max(0.18, min(0.50, 0.20 + cur_e * 0.45))
                    drop_env += (target_lvl - drop_env) * 0.08
                if n == 1:
                    base_c = palette[0]
                else:
                    pos = breath_color_phase % n
                    i0 = int(pos) % n
                    i1 = (i0 + 1) % n
                    frac = pos - int(pos)
                    dr, dg, db = lerp_color_accurate(palette[i0], palette[i1], frac)
                    base_c = (int(dr), int(dg), int(db))
                r, g, b = lerp_color_accurate((0, 0, 0), base_c, drop_env ** 1.4)
            elif mode == "Música — Ecualizador (VU Meter)":
                # Rango dinámico adaptativo (piso + techo móvil) para que baje de verdad en silencios/valles y suba al 100% en picos
                sens = 0.6 + (speed_pct / 100.0) * 1.4
                raw_eq = (self.audio.audio_level * 0.45 + self.audio.bass_level * 0.40 + self.audio.mid_level * 0.25) * sens

                # Techo móvil (baja lento) y piso móvil (sube lento, baja rápido)
                eq_peak_auto = max(0.15, eq_peak_auto * 0.990, raw_eq)
                if raw_eq < eq_floor_auto:
                    eq_floor_auto = eq_floor_auto * 0.85 + raw_eq * 0.15
                else:
                    eq_floor_auto = eq_floor_auto * 0.992 + raw_eq * 0.008

                span = max(0.08, eq_peak_auto - eq_floor_auto)
                # Estira el rango dinámico entre el piso y el techo actual de la canción
                norm = max(0.0, min(1.0, (raw_eq - eq_floor_auto * 0.85) / span))
                # Si casi no hay sonido real, apagar
                if raw_eq < 0.04:
                    norm = 0.0
                target_eq = norm ** 1.8

                if target_eq >= eq_level:
                    # Subida rápida tipo VU meter
                    eq_level += (target_eq - eq_level) * 0.78
                    eq_fall_vel = 0.0
                else:
                    # Caída marcada con gravedad tipo ecualizador real (llega hasta casi apagado)
                    eq_fall_vel += 4.8 * dt
                    eq_level = max(0.0, max(target_eq, eq_level - eq_fall_vel * dt))

                if n == 1:
                    base_c = palette[0]
                else:
                    pos = eq_level * (n - 1)
                    i0 = min(n - 2, int(pos))
                    frac = max(0.0, min(1.0, pos - i0))
                    er, eg, eb = lerp_color_accurate(palette[i0], palette[i0 + 1], frac)
                    base_c = (int(er), int(eg), int(eb))
                r, g, b = lerp_color_accurate((0, 0, 0), base_c, eq_level ** 1.6)
            else:
                r, g, b = palette[0]

            r_out = int(r * bri)
            g_out = int(g * bri)
            b_out = int(b * bri)

            rgb_tuple = (r_out, g_out, b_out)
            if rgb_tuple != self._last_sent_rgb:
                self._last_sent_rgb = rgb_tuple
                self.ble.send_rgb(r_out, g_out, b_out)
                self._update_preview(r_out, g_out, b_out)

            elapsed = time.perf_counter() - now
            sleep_time = max(0.01, frame_dt - elapsed)
            self.stop_event.wait(sleep_time)

    def _create_tray_image(self):
        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.ellipse((4, 4, 60, 60), fill=(88, 101, 242, 255))
        d.ellipse((14, 14, 50, 50), fill=(0, 220, 255, 255))
        d.ellipse((24, 24, 40, 40), fill=(255, 0, 128, 255))
        return img

    def _hide_to_tray(self):
        if self.is_hidden:
            return
        self.is_hidden = True
        self.root.withdraw()
        if self.tray_icon is None:
            menu = pystray.Menu(
                pystray.MenuItem("Abrir panel", self._show_from_tray, default=True),
                pystray.MenuItem("Iniciar / Pausar efecto", lambda _i, _it: self.root.after(0, self._toggle_effect)),
                pystray.MenuItem("Apagar luces", lambda _i, _it: self.root.after(0, self._turn_off)),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Salir completamente", self._quit_from_tray),
            )
            self.tray_icon = pystray.Icon("FrecuencyRGBEffect", self._create_tray_image(), "FrecuencyRGBEffect — Iván Maldonado", menu)
            threading.Thread(target=self.tray_icon.run, daemon=True).start()

    def _show_from_tray(self, _icon=None, _item=None):
        def show():
            self.is_hidden = False
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()
            if self.tray_icon is not None:
                try:
                    self.tray_icon.stop()
                except Exception:
                    pass
                self.tray_icon = None
        self.root.after(0, show)

    def _quit_from_tray(self, _icon=None, _item=None):
        if self.tray_icon is not None:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
            self.tray_icon = None
        self.root.after(0, self._on_close)

    def _on_close(self):
        self._stop_effect()
        self.ble.shutdown()
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    app = LEDPanelApp(root)
    root.mainloop()
