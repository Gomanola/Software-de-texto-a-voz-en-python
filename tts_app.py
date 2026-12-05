#!/usr/bin/env python3
"""Texto a Voz — lector de texto con selección de voz, velocidad, tono y volumen.

Dos motores:
- Neuronal (edge-tts, requiere internet): voces naturales de Microsoft.
  Reproduce con mpv y exporta directamente a MP3.
- Local (Speech Dispatcher + espeak-ng): funciona sin internet, pero las
  voces suenan robóticas.
"""

import asyncio
import ctypes
import os
import shutil
import signal
import struct
import subprocess
import tempfile
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import edge_tts
import speechd

PLAYER = shutil.which("mpv") or shutil.which("ffplay")
ESPEAK_LIB_NAMES = ["libespeak-ng.so.1", "libespeak-ng.so", "libespeak.so.1"]


# ---------------------------------------------------------------- espeak-ng --

def find_espeak_lib():
    for name in ESPEAK_LIB_NAMES:
        try:
            return ctypes.CDLL(name)
        except OSError:
            continue
    return None


class EspeakExporter:
    """Exporta texto a WAV usando la API C de espeak-ng mediante ctypes."""

    AUDIO_OUTPUT_RETRIEVED = 1

    def __init__(self):
        self.lib = find_espeak_lib()
        self.chunks = None
        self._cb = None

    @property
    def available(self):
        return self.lib is not None

    def _make_callback(self):
        buf = lambda: self.chunks

        @ctypes.CFUNCTYPE(ctypes.c_int,
                          ctypes.POINTER(ctypes.c_short),
                          ctypes.c_int,
                          ctypes.c_void_p)
        def callback(wav, numsamples, events):
            chunks = buf()
            if chunks is not None and numsamples > 0:
                chunks.append((ctypes.c_short * numsamples).from_address(
                    ctypes.addressof(wav))[:])
            return 0  # continuar

        return callback

    def synthesize(self, text, voice=None, rate=160, pitch=50):
        """Devuelve (frecuencia, muestras int16) o None si falla."""
        lib = self.lib
        if lib is None:
            return None

        lib.espeak_SetVoiceByName.argtypes = [ctypes.c_char_p]
        lib.espeak_Synth.argtypes = [ctypes.c_char_p, ctypes.c_size_t,
                                     ctypes.c_uint, ctypes.c_int,
                                     ctypes.c_uint, ctypes.c_uint,
                                     ctypes.c_void_p]

        cb = self._make_callback()
        self._cb = cb  # evitar que el GC libere el callback
        self.chunks = []

        sample_rate = lib.espeak_Initialize(
            self.AUDIO_OUTPUT_RETRIEVED, 22050, None, 0)
        if sample_rate < 0:
            return None
        try:
            lib.espeak_SetSynthCallback(cb)
            if voice:
                lib.espeak_SetVoiceByName(voice.encode("utf-8"))
            lib.espeak_SetParameter(1, rate, 0)   # espeakRATE
            lib.espeak_SetParameter(3, pitch, 0)  # espeakPITCH (0-99)
            text_c = text.encode("utf-8")
            ok = lib.espeak_Synth(text_c, len(text_c) + 1, 0, 0, 0,
                                  0x10, None)  # espeakCHARS_UTF8
            if ok != 0:
                return None
            lib.espeak_Synchronize()
            lib.espeak_SetSynthCallback(ctypes.cast(None, ctypes.c_void_p))
            samples = b"".join(
                struct.pack("<%dh" % len(c), *c) for c in self.chunks)
            return sample_rate, samples
        finally:
            self.chunks = None
            lib.espeak_Terminate()

    def export_wav(self, path, text, voice=None, rate=160, pitch=50):
        result = self.synthesize(text, voice, rate, pitch)
        if not result or not result[1]:
            return False
        sample_rate, samples = result
        n = len(samples) // 2
        header = b"RIFF" + struct.pack("<I", 36 + len(samples)) + b"WAVE"
        header += b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1,
                                        sample_rate, sample_rate * 2, 2, 16)
        header += b"data" + struct.pack("<I", len(samples))
        with open(path, "wb") as f:
            f.write(header + samples)
        return True


# --------------------------------------------------------------- edge-tts ----

def edge_list_voices():
    """[(ShortName, Locale, Gender, FriendlyName), ...]"""
    async def _list():
        return await edge_tts.list_voices()
    try:
        raw = asyncio.run(_list())
    except Exception:
        return []
    out = []
    for v in raw:
        out.append((v["ShortName"], v.get("Locale", ""), v.get("Gender", ""),
                    v.get("FriendlyName", v["ShortName"])))
    return out


def edge_synth_to_file(text, voice, path, rate=0, pitch=0, volume=0):
    """Sintetiza con edge-tts a un archivo. rate/pitch/volume en -100..100."""
    async def _run():
        kw = {}
        if rate:
            kw["rate"] = f"{'+' if rate > 0 else ''}{int(rate)}%"
        if pitch:
            kw["pitch"] = f"{'+' if pitch > 0 else ''}{int(pitch)}Hz"
        if volume:
            kw["volume"] = f"{'+' if volume > 0 else ''}{int(volume)}%"
        com = edge_tts.Communicate(text, voice, **kw)
        await com.save(path)
    asyncio.run(_run())
    return True


# -------------------------------------------------------------------- app ----

def load_voices(client):
    """Lista de voces locales: [(nombre, idioma, variante), ...]"""
    try:
        raw = client.list_synthesis_voices()
    except Exception:
        return []
    voices = []
    for item in raw:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            voices.append((item[0], item[1],
                           item[2] if len(item) > 2 else ""))
    return voices


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Texto a Voz")
        self.minsize(680, 560)

        self.client = None
        self.speaking = False
        self.player_proc = None
        self.exporter = EspeakExporter()
        self.local_voices = []
        self.local_by_lang = {}
        self.local_langs = []
        self.edge_voices = []
        self.edge_by_lang = {}
        self.edge_langs = []

        self._connect()

        self._build_ui()
        self._load_edge_voices()
        self._fill_local_voices()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ------------------------------------------------------------- conexión

    def _connect(self):
        try:
            self.client = speechd.Client()
        except Exception:
            self.client = None  # el motor local no estará disponible

    # ------------------------------------------------------------------- UI

    def _build_ui(self):
        pad = {"padx": 10, "pady": 6}

        # --- motor ---
        engine = ttk.LabelFrame(self, text="Motor de voz")
        engine.pack(fill="x", **pad)
        self.engine_var = tk.StringVar(value="neural")
        ttk.Radiobutton(
            engine, text="Voces neuronales (internet, gran calidad)",
            variable=self.engine_var, value="neural",
            command=self._on_engine_change).pack(side="left", padx=8, pady=4)
        ttk.Radiobutton(
            engine, text="Locales (sin internet, robóticas)",
            variable=self.engine_var, value="local",
            command=self._on_engine_change).pack(side="left", padx=8)

        # --- idioma y voz ---
        top = ttk.Frame(self)
        top.pack(fill="x", **pad)
        ttk.Label(top, text="Idioma:").pack(side="left")
        self.lang_var = tk.StringVar()
        self.lang_combo = ttk.Combobox(top, textvariable=self.lang_var,
                                       state="readonly", width=10)
        self.lang_combo.pack(side="left", padx=(4, 12))
        self.lang_combo.bind("<<ComboboxSelected>>", self._on_lang_change)

        ttk.Label(top, text="Voz:").pack(side="left")
        self.voice_var = tk.StringVar()
        self.voice_combo = ttk.Combobox(top, textvariable=self.voice_var,
                                        state="readonly", width=32)
        self.voice_combo.pack(side="left", padx=(4, 0))
        self.voice_combo.bind("<<ComboboxSelected>>", self._on_voice_change)

        # --- texto ---
        ttk.Label(self, text="Texto a leer:").pack(anchor="w", **pad)
        self.text = tk.Text(self, wrap="word", undo=True, font=("Sans", 12))
        self.text.pack(fill="both", expand=True, padx=10)
        self.text.insert("1.0",
                         "Escribe aquí el texto que quieres escuchar.")

        # --- deslizadores ---
        sliders = ttk.Frame(self)
        sliders.pack(fill="x", **pad)
        self.rate_var = tk.IntVar(value=0)
        self.pitch_var = tk.IntVar(value=0)
        self.volume_var = tk.IntVar(value=0)
        for row, (label, var) in enumerate((
                ("Velocidad", self.rate_var),
                ("Tono", self.pitch_var),
                ("Volumen", self.volume_var))):
            ttk.Label(sliders, text=f"{label}:").grid(
                row=row, column=0, sticky="w", padx=(0, 6))
            ttk.Scale(sliders, from_=-100, to=100, orient="horizontal",
                      variable=var).grid(row=row, column=1, sticky="we",
                                         padx=6)
            val = ttk.Label(sliders, width=5, anchor="e")
            val.grid(row=row, column=2, padx=(0, 10))
            var.trace_add("write", lambda *_a, v=var, l=val: l.config(
                text=str(v.get())))
        sliders.columnconfigure(1, weight=1)

        # --- botones ---
        buttons = ttk.Frame(self)
        buttons.pack(fill="x", **pad)
        ttk.Button(buttons, text="▶ Reproducir", command=self._play).pack(
            side="left", padx=(0, 6))
        ttk.Button(buttons, text="⏸ Pausar", command=self._pause).pack(
            side="left", padx=6)
        ttk.Button(buttons, text="⏹ Detener", command=self._stop).pack(
            side="left", padx=6)
        ttk.Button(buttons, text="💾 Guardar audio…",
                   command=self._save_audio).pack(side="right")

        self.status = ttk.Label(self, text="Listo.",
                                relief="sunken", anchor="w")
        self.status.pack(fill="x", side="bottom")

    # ------------------------------------------------------------ motor/idioma

    @property
    def neural(self):
        return self.engine_var.get() == "neural"

    def _load_edge_voices(self):
        threading.Thread(target=self._load_edge_voices_work,
                         daemon=True).start()

    def _load_edge_voices_work(self):
        voices = edge_list_voices()
        self.after(0, lambda: self._edge_voices_loaded(voices))

    def _edge_voices_loaded(self, voices):
        self.edge_voices = voices
        by_lang = {}
        for name, locale, _g, _f in voices:
            if len(locale) >= 2:
                by_lang.setdefault(locale[:2].lower(), []).append(name)
        self.edge_by_lang = by_lang
        self.edge_langs = sorted(by_lang, key=lambda l: (l != "es", l))
        if not self.edge_voices:
            # sin internet: forzar motor local
            self.engine_var.set("local")
        self._on_engine_change()

    def _fill_local_voices(self):
        if not self.client:
            return
        self.local_voices = load_voices(self.client)
        by_lang = {}
        for name, lang, variant in self.local_voices:
            base = str(lang).split("-")[0].lower()
            by_lang.setdefault(base, []).append((name, lang, variant))
        self.local_by_lang = by_lang
        self.local_langs = sorted(by_lang, key=lambda l: (l != "es", l))

    def _on_engine_change(self):
        if self.neural and self.edge_by_lang:
            langs, by_lang = self.edge_langs, self.edge_by_lang
        else:
            langs, by_lang = self.local_langs, self.local_by_lang
        self.lang_combo["values"] = [
            f"{l} ({len(by_lang.get(l, []))})" for l in langs]
        if by_lang.get("es"):
            self.lang_var.set(f"es ({len(by_lang['es'])})")
        elif langs:
            self.lang_var.set(f"{langs[0]} ({len(by_lang[langs[0]])})")
        self._on_lang_change()

    def _current_lang(self):
        display = self.lang_var.get()
        return display.split(" (")[0] if display else "es"

    def _on_lang_change(self, *_):
        lang = self._current_lang()
        if self.neural and self.edge_by_lang:
            voices = self.edge_by_lang.get(lang, [])
            self.voice_combo["values"] = voices
            if voices:
                self.voice_var.set(voices[0])
        else:
            voices = self.local_by_lang.get(lang, [])
            self.voice_combo["values"] = [n for n, _l, _v in voices]
            if voices:
                base = next((n for n, l, v in voices if not v), voices[0][0])
                self.voice_var.set(base)
        self._on_voice_change()

    def _on_voice_change(self, *_):
        if not self.neural and self.client:
            try:
                self.client.set_language(self._current_lang())
            except Exception:
                pass
            try:
                self.client.set_synthesis_voice(self.voice_var.get())
            except Exception:
                pass
        self.status.config(text=f"Voz seleccionada: {self.voice_var.get()}")

    def _current_voice_espeak(self):
        lang = self._current_lang()
        for name, vlang, variant in self.local_by_lang.get(lang, []):
            if name == self.voice_var.get():
                vlang = str(vlang)
                if variant and variant != "none":
                    return f"{vlang}+{variant}"
                return vlang
        return "es"

    # ------------------------------------------------------------ reproducción

    def _play(self):
        text = self.text.get("1.0", "end").strip()
        if not text:
            messagebox.showinfo("Texto a Voz", "No hay texto que leer.")
            return
        self._stop_player()
        if self.neural:
            if not self.edge_by_lang:
                messagebox.showwarning(
                    "Texto a Voz",
                    "No hay voces neuronales disponibles (¿sin internet?).\n"
                    "Usa el motor local.")
                return
            if not PLAYER:
                messagebox.showwarning("Texto a Voz",
                                       "No se encontró mpv ni ffplay.")
                return
            self.status.config(text="Sintetizando…")
            voice = self.voice_var.get()
            rate, pitch, vol = (self.rate_var.get(), self.pitch_var.get(),
                                self.volume_var.get())
            tmp = os.path.join(tempfile.gettempdir(), "tts_play.mp3")

            def work():
                try:
                    edge_synth_to_file(text, voice, tmp, rate, pitch, vol)
                except Exception as e:
                    self.after(0, lambda: self.status.config(
                        text=f"Error al sintetizar: {e}"))
                    return
                if not (os.path.exists(tmp) and
                        os.path.getsize(tmp) > 0):
                    self.after(0, lambda: self.status.config(
                        text="No se pudo generar el audio."))
                    return
                self.after(0, self._start_player, tmp)

            threading.Thread(target=work, daemon=True).start()
        else:
            if not self.client:
                self._connect()
                if not self.client:
                    messagebox.showerror(
                        "Texto a Voz",
                        "No se pudo conectar a Speech Dispatcher.")
                    return
            try:
                self.client.set_language(self._current_lang())
                self.client.set_rate(self.rate_var.get())
                self.client.set_pitch(self.pitch_var.get())
                self.client.set_volume(self.volume_var.get())
                self.client.speak(text)
                self.status.config(
                    text="Reproduciendo… (usa Detener para cancelar)")
            except Exception as e:
                self.status.config(text=f"Error al reproducir: {e}")

    def _start_player(self, path):
        self.speaking = True
        self.status.config(text="Reproduciendo…")
        self.player_proc = subprocess.Popen(
            [PLAYER, "--no-terminal", "--really-quiet", path],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        threading.Thread(target=self._wait_player, daemon=True).start()

    def _wait_player(self):
        proc = self.player_proc
        if proc:
            proc.wait()
            if self.player_proc is proc:
                self.after(0, lambda: self.status.config(text="Listo."))
                self.speaking = False

    def _stop_player(self):
        if self.player_proc:
            try:
                self.player_proc.terminate()
            except Exception:
                pass
            self.player_proc = None
        self.speaking = False

    def _pause(self):
        if self.player_proc:
            try:
                # congelar / reanudar el proceso del reproductor
                if self.speaking:
                    os.kill(self.player_proc.pid, signal.SIGSTOP)
                    self.speaking = False
                    self.status.config(text="En pausa.")
                else:
                    os.kill(self.player_proc.pid, signal.SIGCONT)
                    self.speaking = True
                    self.status.config(text="Reproduciendo…")
            except OSError:
                pass
        elif self.client:
            try:
                self.client.pause()
                self.status.config(text="En pausa.")
            except Exception:
                pass

    def _stop(self):
        if self.neural:
            self._stop_player()
        elif self.client:
            try:
                self.client.stop()
            except Exception:
                pass
        self.status.config(text="Detenido.")

    # ---------------------------------------------------------------- guardado

    def _save_audio(self):
        text = self.text.get("1.0", "end").strip()
        if not text:
            messagebox.showinfo("Texto a Voz", "No hay texto que guardar.")
            return
        if self.neural:
            default_ext = ".mp3"
            types = [("Archivo MP3", "*.mp3"), ("Archivo WAV", "*.wav")]
        else:
            default_ext = ".wav"
            types = [("Archivo WAV", "*.wav"), ("Archivo MP3", "*.mp3")]
        path = filedialog.asksaveasfilename(
            defaultextension=default_ext, filetypes=types,
            initialfile="voz" + default_ext)
        if not path:
            return
        want_mp3 = path.lower().endswith(".mp3")
        self.status.config(text="Generando audio…")

        if self.neural:
            voice = self.voice_var.get()
            rate, pitch, vol = (self.rate_var.get(), self.pitch_var.get(),
                                self.volume_var.get())

            def work():
                tmp = path if want_mp3 else path + ".tmp.mp3"
                try:
                    edge_synth_to_file(text, voice, tmp, rate, pitch, vol)
                    ok = os.path.exists(tmp) and os.path.getsize(tmp) > 0
                except Exception:
                    ok = False
                if ok and not want_mp3:
                    ok = _mp3_to_wav(tmp, path)
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
                self.after(0, lambda: self._save_done(ok, path))

            threading.Thread(target=work, daemon=True).start()
        else:
            if not self.exporter.available:
                messagebox.showwarning(
                    "Texto a Voz",
                    "No se encontró libespeak-ng en el sistema;\n"
                    "no se puede exportar el audio.")
                return
            voice = self._current_voice_espeak()
            rate = 160 + self.rate_var.get()  # 60..360
            pitch = 50 + self.pitch_var.get() // 2  # 0..99

            def work2():
                wav_path = path if not want_mp3 else path + ".tmp.wav"
                ok = self.exporter.export_wav(wav_path, text, voice,
                                              rate, pitch)
                if ok and want_mp3:
                    ok = _wav_to_mp3(wav_path, path)
                    try:
                        os.remove(wav_path)
                    except OSError:
                        pass
                self.after(0, lambda: self._save_done(ok, path))

            threading.Thread(target=work2, daemon=True).start()

    def _save_done(self, ok, path):
        if ok:
            self.status.config(text=f"Guardado: {path}")
        else:
            messagebox.showerror("Texto a Voz",
                                 "No se pudo generar el archivo de audio.")

    # ------------------------------------------------------------------ cierre

    def _on_close(self):
        self._stop_player()
        if self.client:
            try:
                self.client.stop()
                self.client.close()
            except Exception:
                pass
        self.destroy()


# ------------------------------------------------------------- conversiones --

def _wav_to_mp3(wav_path, mp3_path):
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", wav_path,
             "-codec:a", "libmp3lame", "-qscale:a", "2", mp3_path],
            check=True)
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


def _mp3_to_wav(mp3_path, wav_path):
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", "-i", mp3_path,
             "-codec:a", "pcm_s16le", wav_path],
            check=True)
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


if __name__ == "__main__":
    app = App()
    app.mainloop()
