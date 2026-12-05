# Texto a Voz

Lector de texto a voz para escritorio Linux. Funciona sin conexión a internet.

## Uso

```bash
python3 tts_app.py
```

(o doble clic en `lanchar.sh`)

## Qué hace

- **Dos motores de voz**:
  - **Neuronales** (por defecto): voces naturales de Microsoft vía edge-tts
    (requiere internet). 315 voces en 77 idiomas; 45 en español (Elvira,
    Alvaro y Ximena para España; voces de Argentina, México, Colombia…).
  - **Locales**: espeak-ng vía Speech Dispatcher, sin internet pero robóticas.
- **Reproducción**: ▶ / ⏸ / ⏹.
- **Velocidad, tono y volumen**: deslizadores de -100 a +100, aplicados
  también al exportar.
- **Guardar audio**: MP3 (y WAV) con el motor elegido.

## Requisitos (ya presentes en este equipo)

- Python 3 con `tkinter`
- Paquete `edge-tts` (instalado con pip)
- `mpv` o `ffplay` para reproducir
- Motor local: módulo `speechd` (paquete `python3-speechd`), Speech Dispatcher
  y `libespeak-ng.so.1` para exportar
- `ffmpeg` para conversiones de formato

## Detalles técnicos

- La reproducción va por Speech Dispatcher (IPP/SSIP), que enruta a la voz
  seleccionada.
- La exportación a WAV llama a la API C de espeak-ng mediante `ctypes` y
  construye el archivo WAV a mano.
