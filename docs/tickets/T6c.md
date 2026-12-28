# Ticket 6c — 3 cierres definitivos tras el stress test real (PrusaSlicer, GitHub, Printables)

## Contexto
El stress test real con Ace logró abrir y laminar un STL de prueba en PrusaSlicer (14 min, 2,31 g, 15 capas), GitHub Issues, Printables, Hacker News, oclusión (`window_occluded`), portapapeles de 6.240 B intacto y **0 procesos tras 60 s en reposo**, pero destapó 3 causas raíz que vamos a cerrar definitivamente para sellar `kessel` v1:

1. **`type` tras `click(element=campo)` puede teclear sin foco real** (pasó en GitHub y Printables; peligroso en apps con atajos de una tecla como Gmail).
2. **Solape de coordenadas en `DP-1` (`origin=1440,-111`, `1920x1056`):** la heurística «adivinar si es local o global» confundió `x=1558` (píxel de la foto) con coordenada global porque `1558 >= 1440`, clicando 1.440 px a la izquierda.
3. **PrusaSlicer no disparó el suplemento visual híbrido:** expuso solo 5 controles (3 con nombre = 60 %), superando el umbral `<25 %`, pero dejando invisible el lienzo 3D y los iconos.

## Reglas estrictas
1. Trabaja SOLO dentro de `<repo>`. No toques `~/.hermes/` ni `~/.config/`.
2. Mantén todos los tests pasando en los 3 entornos (Python 3.14, venv 3.11 de Hermes, y venv 3.11 + `PYTHONPATH=~/.hermes/hermes-agent:.`).
3. No hagas `git commit`.

## Especificación de los 3 arreglos

### 1. Enlace seguro `click(element=editable)` -> `type_text` (`kessel/adapters/hermes/__init__.py` + `kessel/drivers/hyprland_atspi/input_wl.py`)
- En `input_wl.py`: en `press_atspi(atspi, element)`, cuando `element.attributes.get("editable")` es `True` (o `element.role in ("entry", "text", "password text", "combo box")`), además de `Action.DoAction(0)` intentar `Component.GrabFocus()` (si falla por D-Bus no rompe el resultado de `DoAction`, pero ayuda a enfocar el campo).
- En `kessel/adapters/hermes/__init__.py`:
  - Guardar por índice en el último snapshot cuáles elementos son editables (`_last_editable: set[int]`).
  - Cuando `click(element=N)` se ejecuta sobre un elemento `N in self._last_editable`: guardar `self._pending_fill = (N, token)` (igual que cuando `set_value` devuelve `background_unavailable`).
  - Cuando se llama `click(element=N)` sobre un elemento NO editable, o `click(x=..., y=...)`, o una nueva `capture(...)`, limpiar `self._pending_fill = None` (para que escribir sobre apps opacas tras clic visual siga usando `type_raw`).
  - Cuando `type_text(text, delivery_mode="foreground")` se ejecuta y `self._pending_fill` está activo: enrutar siempre a `fill(index=N, token=token, text=text, delivery_mode="foreground")` de Kessel (que verifica `has_focus()` real, pega atómicamente, lee de vuelta y **rechaza con `focus_failed` si el campo no ganó el foco**, evitando teclear a ciegas sobre la página!). Limpiar `_pending_fill` solo tras éxito o `stale_element`.
  - Si `type_text` se llama en `background` con `_pending_fill` activo: intentar primero `fill(..., delivery_mode="background")` (si el widget soporta `EditableText` funciona en segundo plano; si no, devuelve `background_unavailable` con `escalation.recommended="foreground"`).
  - Añadir tests unitarios cubriendo:
    - `click(element=editable)` + `type_text(foreground)` enruta a `fill` sobre ese campo exacto (no a `type_raw` a ciegas).
    - `click(element=editable)` + fallo de foco devuelve `focus_failed` sin enviar teclas sueltas.
    - `click(element=button)` o `click(x, y)` limpia `_pending_fill` y deja funcionar `type_text` normal en apps opacas.

### 2. Espacio único 1:1 de captura `(0..w, 0..h)` sin heurísticas ambiguas (`kessel/adapters/hermes/__init__.py`)
- Revisar en solo lectura `~/.hermes/hermes-agent/tools/computer_use/tool.py` cómo formatea `CaptureResult` cuando `elements[i].bounds` está dentro de `(0..width, 0..height)` (confirmando que así no hay contradicción con píxeles del PNG!).
- En `KesselBackend.capture(...)`:
  - Cuando hay un origen de ventana/monitor `(ox, oy)` y tamaño `(w, h)`:
    - Convertir los `bounds` de cada `UIElement` a **coordenadas relativas a la captura `(int(round(gx - ox)), int(round(gy - oy)), int(round(gw)), int(round(gh)))`** (acotando o dejando `(0,0,0,0)` si el elemento no tiene `rect`).
    - Guardar `_last_capture_origin = (ox, oy)` y `_last_capture_size = (w, h)`.
    - Nota clara en `CaptureResult.note`: `"Coordinates are image/window-relative logical pixels (0..{w}, 0..{h})."` (sin pedir al modelo que sume orígenes de monitor).
- Reemplazar la heurística ambigua en `resolve_point_coords(x, y, origin, size)`:
  - Si `origin` es `(ox, oy)` (de una captura previa), **SIEMPRE** devolver `(ox + x, oy + y)` — cero adivinanzas, funciona para cualquier monitor incluyendo `DP-1` con `origin=(1440, -111)` y `x=1558` -> `2998, 238`!
  - Si `origin is None` (no hubo captura previa), devolver `(x, y)` tal cual.
- Actualizar los tests unitarios en `tests/unit/test_stdio_and_hermes_adapter.py` incluyendo el caso exacto que falló en Printables: ventana en `DP-1` con `origin=(1440, -111)`, tamaño `1920x1056`, clic en `(1558, 349)` -> debe traducirse **exactamente** a `(2998.0, 238.0)`!

### 3. Umbral híbrido para ventanas grandes con pocos controles (`kessel/adapters/hermes/__init__.py`)
- Ampliar `needs_visual_supplement(elements: list[dict], width: int = 0, height: int = 0) -> bool`:
  - `True` si `not elements`.
  - `True` si proporción de elementos con etiqueta no vacía `< 0.25`.
  - `True` si `len(elements) <= 8` y `width * height >= 400_000` (caso PrusaSlicer: ventana `1920x1056` con solo 5 controles, 3 etiquetados -> adjunta PNG automáticamente!).
  - `False` para diálogos pequeños (ej. `896x326 = 292.096` con 3 botones -> 0 PNG) y para ventanas ricas como Brave/Antigravity (>8 controles etiquetados -> 0 PNG).
- Pasar `width` y `height` reales del snapshot al llamar a `needs_visual_supplement(...)` en `KesselBackend.capture()`.
- Añadir tests unitarios para los 4 casos: PrusaSlicer (`1920x1056`, 5 controles, 3 con nombre -> `True`), diálogo pequeño (`896x326`, 3 botones -> `False`), OrcaSlicer (36 sin etiqueta -> `True`), Brave (31 etiquetados -> `False`).

## Verificación obligatoria antes de terminar
Ejecuta los 3 suites:
1. `/usr/bin/python3 -m unittest discover -s tests/unit -v`
2. `~/.hermes/hermes-agent/venv/bin/python -m unittest discover -s tests/unit -v`
3. `PYTHONPATH=~/.hermes/hermes-agent:. ~/.hermes/hermes-agent/venv/bin/python -m unittest discover -s tests/unit -v`
(Si el test de límite de líneas de `adapters/hermes/__init__.py` queda ajustado, mantenlo limpio y conciso). No hagas `git commit`. Resume cambios y tests.
