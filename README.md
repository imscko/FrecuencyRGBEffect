# FrecuencyRGBEffect — Controlador RGB Reactivo al Audio & MohuanLED Studio

![Windows](https://img.shields.io/badge/OS-Windows%2010%20%7C%2011%20(64--bit)-0078D6?logo=windows)
![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python)
![Android](https://img.shields.io/badge/Android-APK%20Included-3DDC84?logo=android)
![Version](https://img.shields.io/badge/Version-1.0.0-2ea44f)
![License](https://img.shields.io/badge/License-MIT-blue)

Suite completa de control de iluminación RGB reactiva al audio del sistema en tiempo real para dispositivos **MohuanLED**, incluyendo ejecutable principal para PC (**`FrecuencyRGBEffect.exe`**), versión de estudio (**`MohuanLED_Studio.exe`**) y aplicación móvil complementaria (**`MohuanLED_Studio.apk`**).

---

## 🎯 ¿Qué problemas soluciona?

- **Iluminación RGB sin sincronización de audio:** Permite que dispositivos **MohuanLED** reaccionen en tiempo real a las frecuencias de audio del sistema sin depender de suites pesadas.
- **Control multiplataforma:** Unifica el manejo de los LEDs en PC (`FrecuencyRGBEffect.exe` / `MohuanLED_Studio.exe`) y Android (`MohuanLED_Studio.apk`).
- **Baja latencia en captura de audio:** Incluye `proc_audio.exe` para analizar el audio de Windows con mínimo impacto en el rendimiento.

---

## ✨ Características Principales

- **`FrecuencyRGBEffect.exe`**: Ejecutable principal standalone (empaquetado con PyInstaller) para efectos RGB sincronizados por frecuencia de audio en tiempo real.
- **`proc_audio.exe` (`proc_audio.cs`)**: Utilidad nativa ultra-ligera en C# para captura y análisis de audio de baja latencia en Windows.
- **`MohuanLED_Studio.exe` y `MohuanLED_Studio.apk`**: Panel de control completo para escritorio y Android.
- **Código fuente abierto**: `led_panel.py`, `scan.py`, `inspect_device.py`, `test_color.py` y `config.json`.

---

## 📋 Requisitos del Sistema

### Para ejecutar `FrecuencyRGBEffect.exe` (usuario final)
| Componente | Requisito |
| :--- | :--- |
| **Sistema Operativo** | Windows 10 / Windows 11 (x64) |
| **Runtime** | **.NET Framework 4.7.2+** (para `proc_audio.exe`) |
| **Hardware** | Dispositivo LED compatible (MohuanLED / USB / Bluetooth según tu controlador) |
| **Audio** | Dispositivo de salida de audio activo en Windows |
| **Permisos** | Usuario estándar |

### Para ejecutar desde código fuente (desarrolladores)
- **Python 3.10+**
- **PyInstaller** (para compilar los `.spec` a `.exe`)
- **.NET Framework 4.7.2+ / `csc.exe`** (para compilar `proc_audio.cs`)

---

## 🚀 Instalación y Uso

1. Descarga **`FrecuencyRGBEffect.exe`** (y opcionalmente **`MohuanLED_Studio.apk`**) desde la sección de [Releases](../../releases).
2. Asegúrate de tener tu controlador LED conectado y audio reproduciéndose en Windows.
3. Ejecuta **`FrecuencyRGBEffect.exe`**.
4. Configura tu dispositivo y los efectos deseados en la interfaz (la configuración se guarda en `config.json`).

---

## 🗂️ Control de Versiones (Changelog)

### `v1.0.0` (2026-12-28)
- Lanzamiento inicial de `FrecuencyRGBEffect.exe`.
- Incluye `MohuanLED_Studio.exe`, `MohuanLED_Studio.apk` y utilidad de audio `proc_audio.exe`.

---

## 💖 Apoya el Proyecto / Donaciones

Si **FrecuencyRGBEffect** le dio vida a tu setup con iluminación reactiva al audio, apoya el desarrollo con una donación:

- [![Donar con PayPal](https://img.shields.io/badge/PayPal-Donar%20con%20PayPal-00457C?logo=paypal&logoColor=white)](https://www.paypal.com/donate/?hosted_button_id=EJV2WGUVFABBU)
- 💳 **Enlace directo de PayPal**: [Apoyar con una donación](https://www.paypal.com/donate/?hosted_button_id=EJV2WGUVFABBU)
- ⭐ **GitHub**: ¡Deja una estrella en el repositorio!

---

## 👤 Autor

Desarrollado por **imscko** — [@imscko](https://github.com/imscko)
