# Ticket 6b — 5 arreglos reales detectados en la batería E2E de Ace y sondeo de OrcaSlicer

## Contexto
La batería E2E de 7 pruebas en Hermes con `kessel` dio **GO** (6 OK / 1 PARCIAL / 0 FALLOS frente a 1 OK / 2 PARCIAL / 3 FALLO de `cua-driver`), pero reveló 4 fallos concretos + 1 hallazgo en OrcaSlicer que debemos cerrar antes del stress test real (PrusaSlicer + un STL de prueba + webs complejas):

1. **Oclusión de ventana en capturas visuales (`visual.py`):** con Antigravity tapada por `special:scratchpad` (Hermes), `grim -g` devolvió la imagen de Hermes etiquetada como Antigravity.
2. **Desajuste de coordenadas PNG vs escritorio (`adapters/hermes/__init__.py`):** en una captura visual de ventana con `origin=(1690, 969)`, el LLM pasó coordenadas relativas a la imagen y el scroll/clic cayó fuera.
3. **Portapapeles no restaurado tras escribir en X (`input_wl.py`):** un portapapeles previo de ~5.600 chars se perdió (se quedó `"prueba kessel"`).
4. **0 MB RAM en reposo real (`stdio_server.py` + `adapters/hermes/__init__.py`):** Hermes cachea el backend mientras la sesión abierta existe, dejando `serve-stdio` (~65 MB) vivo en reposo.
5. **Apps híbridas con controles sin etiqueta (OrcaSlicer/PrusaSlicer):** AT-SPI devuelve 36 campos numéricos con `label=""` y 0 botones OpenGL; como `len(elements) > 0`, `mode="som"` no adjuntaba PNG y dejaba ciego al modelo.

## Reglas estrictas
1. Trabaja SOLO dentro de `<repo>`. No toques `~/.hermes/` ni `~/.config/`.
2. Mantén todos los tests pasando en los 3 entornos (Python 3.14, venv 3.11 de Hermes, y venv 3.11 + `PYTHONPATH=~/.hermes/hermes-agent:.`).
3. No hagas `git commit`.

## Especificación de los 5 arreglos

### 1. Detección de oclusión en `kessel/drivers/hyprland_atspi/visual.py`
- Añadir helper puro `detect_occlusion(target_client: dict, clients: list[dict], monitors: list[dict]) -> str | None`:
  - Comprueba el monitor de `target_client`.
  - Si ese monitor tiene un `specialWorkspace` activo con nombre no vacío (`specialWorkspace.name`) y `target_client["workspace"]["name"] != special_ws_name`, devuelve un motivo claro: `"covered by active special workspace '<special_ws_name>'"` (incluyendo la clase/título de la ventana que está en ese special workspace si se encuentra en `clients`).
  - Además, si en el mismo workspace activo existe otra ventana visible (`mapped` y no `hidden`, distinta de `target_client`) que sea `fullscreen` (valor truthy) o `floating=True` con intersección de área `> 50 %` sobre `target_client` (y solo cuando `target_client` no es la ventana enfocada o la otra sí lo es / es floating encima de tiled), devuelve `"covered by '<class>' ('<title>')"`.
  - Si `target_client` ESTÁ en el `specialWorkspace` activo de su monitor, NO se considera ocluida (se puede capturar con normalidad).
- En `capture_screen()`: antes de ejecutar `grim`, comprobar `detect_occlusion(...)`. Si devuelve motivo: **NO** lanzar `grim` ni devolver una foto engañosa; devolver `Snapshot(snapshot_id="", window=window, elements=elements or [], width=0, height=0, mode="vision", image_b64=None, image_mime=None, note=f"window_occluded: {reason}. Focus the target window or hide the covering overlay before visual capture, or use mode='ax'.")`.

### 2. Resolución inteligente de coordenadas en `kessel/adapters/hermes/__init__.py`
- Añadir helper puro `resolve_point_coords(x: float, y: float, origin: tuple[float, float] | None, size: tuple[int, int] | None) -> tuple[float, float]`:
  - Si `origin` (`ox, oy`) y `size` (`w, h`) están disponibles (de la última captura de ventana) y `(ox, oy) != (0, 0)`:
    - Si `0 <= x <= w` y `0 <= y <= h` **y** el punto NO cae ya dentro de la caja global de la ventana (`not (ox <= x <= ox + w and oy <= y <= oy + h)`), convertir a globales `(ox + x, oy + y)`.
    - En caso contrario, devolver `(x, y)` sin tocar.
- En `KesselBackend`:
  - Extraer `(origin_x, origin_y)` y `(width, height)` al recibir una captura con imagen (desde `snapshot.window.rect.global_rect` o desde `origin=X,Y` en `note`) y guardarlos en `_last_capture_origin` / `_last_capture_size`.
  - Usar `resolve_point_coords` en `click(x=..., y=...)` y `scroll(x=..., y=...)` antes de llamar a `click_xy` / `scroll` del servidor stdio.
  - Hacer la nota de captura aún más clara sobre que se aceptan tanto píxeles de la imagen como coordenadas globales.

### 3. Restauración fiable del portapapeles en `kessel/drivers/hyprland_atspi/input_wl.py`
- Revisar `save_clipboard()` y `restore_clipboard()`:
  - Aumentar timeouts: `save_clipboard` de `0.3s` a `1.5s` (leer `wl-paste --list-types` con timeout `1.0s`; leer texto con `wl-paste --type text/plain;charset=utf-8 --no-newline` y fallback a `wl-paste --no-newline`, timeout `1.5s`).
  - En `_wl_copy(text)` y `restore_clipboard(prev)`: `wl-copy` en Wayland hace fork de un proceso hijo para servir el portapapeles; usar timeout `2.0s` y `start_new_session=True` (para que no muera si cambia el grupo de procesos), y en `restore_clipboard(prev)` si `prev is not None`, hacer un intento principal y, si falla el rc, un reintento breve tras 50 ms.
  - Añadir tests unitarios en `tests/unit/test_input_and_cli.py` probando guardado y restauración de texto largo (10.000 caracteres) y fallback de MIME `text/plain;charset=utf-8`.

### 4. `--idle-timeout` en `kessel/cli/stdio_server.py` + auto-respawn en `kessel/adapters/hermes/__init__.py`
- En `kessel/cli/stdio_server.py`:
  - Añadir parámetro `idle_timeout: float | None = None` a `serve_stdio(...)` y flag CLI `--idle-timeout FLOAT` (default `0`, donde `<= 0` significa sin timeout).
  - Cuando `idle_timeout` es `> 0` y `in_stream` tiene `fileno()` válido (pipe/stdin real, no `StringIO` en tests), usar `select.select([in_stream], [], [], idle_timeout)` antes de `readline()`. Si expira sin datos, salir limpiamente devolviendo `0` (cerrando el proceso y liberando el 100 % de la RAM!).
- En `kessel/adapters/hermes/__init__.py`:
  - Pasar `--idle-timeout <secs>` al arrancar `serve-stdio`, leyendo `KESSEL_IDLE_TIMEOUT` (default `60` segundos; `"0"` desactiva).
  - En `_rpc(...)`: si `self._proc` ya terminó (`self._proc.poll() is not None`) —por ejemplo por idle timeout— **relanzar automáticamente** el subproceso llamando a `self._spawn()` (reseteando `_last_tokens` para que cualquier `click(element=N)` viejo devuelva `stale_element` en vez de fallar con BrokenPipe!).
  - Añadir test unitario real con `--idle-timeout 0.25` verificando que:
    1. Tras 0,4 s de inactividad, `proc.poll()` deja de ser `None` (el proceso murió solo -> 0 MB RAM!).
    2. La siguiente llamada `backend.list_windows()` relanza `serve-stdio` automáticamente y devuelve las ventanas OK!

### 5. Detección de apps híbridas sin etiquetas (tipo OrcaSlicer / PrusaSlicer)
- Añadir helper puro `needs_visual_supplement(elements: list[dict]) -> bool` en `kessel/adapters/hermes/__init__.py`:
  - Si `not elements`: devuelve `True`.
  - Si hay elementos pero la proporción con `(e.get("label") or "").strip() != ""` es `< 0.25` (ej. OrcaSlicer con 36 campos sin etiqueta y 0 botones etiquetados): devuelve `True`.
  - En caso contrario (Brave, Antigravity, Omawrite, LibreOffice Writer): devuelve `False`.
- En `KesselBackend.capture(mode="som", ...)`: si `inspect()` devolvió elementos pero `needs_visual_supplement(elements)` es `True`, pedir también `capture_visual` al servidor stdio y adjuntar `png_b64` + `image_mime_type` + nota `hybrid_ui: most AT-SPI controls lack labels; visual screenshot attached` al `CaptureResult` (conservando igualmente los `elements`!).
- Añadir tests unitarios cubriendo el caso híbrido (36 elementos sin etiqueta -> adjunta PNG) frente a Brave/Antigravity (etiquetados -> 0 PNG).

## Verificación obligatoria antes de terminar
Ejecuta los 3 suites:
1. `/usr/bin/python3 -m unittest discover -s tests/unit -v`
2. `~/.hermes/hermes-agent/venv/bin/python -m unittest discover -s tests/unit -v`
3. `PYTHONPATH=~/.hermes/hermes-agent:. ~/.hermes/hermes-agent/venv/bin/python -m unittest discover -s tests/unit -v`
Resume los archivos modificados y tests añadidos. No hagas `git commit`.
