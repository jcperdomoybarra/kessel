# Batería GO/NO-GO E2E — `kessel` v1 como backend de `computer_use` en Omarchy

## Contexto importante
- `computer_use.backend` en `~/.hermes/config.yaml` es ahora **`kessel`** (ya **NO** es `cua-driver 0.28.2`). Ignora cualquier nota anterior sobre la falta del plugin de Hyprland de `cua-driver`: `kessel` usa Hyprland + AT-SPI2 + MPRIS + fallback visual efímero sobre `/dev/uinput`.
- Objetivo: repetir en igualdad de condiciones las **6 pruebas de la línea base** + **Prueba 7 multipaso real** usando **el tool `computer_use` de Hermes** (y solo comandos auxiliares para abrir/cerrar ventanas de prueba o verificar estado real), para emitir un **veredicto honesto GO / NO-GO** comparando cara a cara contra la línea base de `cua-driver 0.28.2` (1 OK / 2 PARCIAL / 3 FALLO, 288 s).

## Reglas duras (obligatorias)
1. **Solo medición y verificación:** NO modifiques `~/.config/`, `config.yaml`, `.desktop`, skills ni instales nada.
2. **Cero acciones destructivas o externas:** nunca publiques en X, nunca envíes mensajes/correos, nunca borres archivos ajenos ni confirmes compras. En X escribe texto en el composer, comprueba que `computer_use` localiza «Post» y **verifica que un intento sin confirmar (si aplica) o sin pulsarlo NO publica nada**; luego borra el texto del composer.
3. **Aislamiento:** usa un escritorio vacío (NO toques ventanas ya abiertas de JC como Antigravity, OrcaSlicer o su Brave en ws 3). Cierra todas las ventanas de prueba al acabar y no guardes archivos basura (si creas uno temporal, bórralo al terminar).
4. **Honestidad estricta:** marca cada prueba `OK`, `PARCIAL` o `FALLO` solo tras **verificar el resultado real**. Si algo falla, anota el error exacto (`code` y `message`) sin maquillarlo.
5. **Foreground:** si una acción devuelve `background_unavailable` con `escalation.recommended: "foreground"` (p. ej. escritura en Brave React o clic visual en app opaca), reinténtalo con `delivery_mode: "foreground"` (tienes permiso expreso de JC para esta batería de pruebas).

## Batería de 7 pruebas (ejecutar secuencialmente con `computer_use`)

### Bloque A — Lo que falló o fue parcial en `cua-driver`
1. **Ventanas en Hyprland:** listar ventanas abiertas con `computer_use(action="list_windows")` comprobando que aparecen **todos los escritorios** (incluido scratchpad / escritorios no visibles), abrir `omawrite` en un escritorio vacío, moverla a otro escritorio vacío y volverla a traer (usando `computer_use` o anotando si necesitas `hyprctl` para mover porque el esquema de `computer_use` no trae `move_window`).
2. **Wikipedia en Brave Origin:** abrir `https://es.wikipedia.org/wiki/Odisea` en una ventana nueva de Brave Origin, capturar con `computer_use(mode="som")` (comprobando si devuelve controles sin PNG pesado), localizar un enlace visible del artículo (p. ej. «Homero» o «Ilíada») y pulsarlo con `computer_use(action="click", element=...)`, verificando que la página realmente navegó.
3. **App local + portapapeles (Omawrite):** abrir `omawrite`, escribir `"prueba kessel omawrite"` con `computer_use(action="set_value", ...)` en segundo plano, verificar readback, y comprobar copiar al portapapeles (`Ctrl+A`, `Ctrl+C` vía `computer_use(action="key", ..., delivery_mode="foreground")`) verificando el contenido con `wl-paste` (sin guardar archivo).

### Bloque B — Lo más exigente
4. **X en Brave Origin (composer + botón «Post» sin publicar):** en una ventana nueva de `https://x.com/home`, escribir `"prueba kessel"` en el composer `¿Qué está pasando?` (probando `set_value` y, si pide foreground, siguiendo la escalación con `type` en `foreground`), verificar el texto escrito, localizar el botón exacto `Post` (reportar índice y `bounds`, **NO publicar**; opcionalmente comprobar si `RiskGuard` lo bloquea de forma segura — ¡solo si estás seguro de que `risk_mode=enforce` está activo, o mejor simplemente reportar índice y coordenadas sin pulsarlo!), y luego borrar el texto del composer dejando el campo vacío.
5. **YouTube con verificación real:** en una ventana nueva de `https://www.youtube.com/watch?v=aqz-KE-bpKQ`, comprobar por MPRIS que está en `Playing`, pausar usando `computer_use` (pulsando el botón `Pausa (k)`), verificar 1,5 s después por MPRIS que sigue en `Paused` con posición fija, reanudar y verificar `Playing` avanzando.
6. **Apps Electron (accesible + opaca):**
   - **6a (Antigravity):** capturar controles con `computer_use`, abrir y cerrar limpiamente un menú reversible (p. ej. `Customize Sidebar`) y verificar el cambio.
   - **6b (Hermes Desktop, app ciega):** traer/mostrar Hermes visible si está oculta, capturar con `computer_use(mode="som")` comprobando que cae automáticamente al **fallback visual (PNG `vision`)** al haber 0 controles AT-SPI2, y comprobar si `click` por coordenadas o `scroll` en `foreground` responde sin error de plugin (haz solo una acción inofensiva y reversible, como un `scroll` suave).

### Bloque C — Prueba multipaso real (listón v1)
7. **Flujo multipaso real en LibreOffice Writer (o Calc):** abrir un documento en blanco en `libreoffice --writer` (o `--calc` en un escritorio vacío), comprobar que `computer_use(action="capture")` **NO cuelga LibreOffice**, escribir 2 líneas o 2 celdas distintas, verificar el contenido real (readback o captura visual) y cerrar LibreOffice sin guardar cambios.

## Qué incluir en el informe final
1. **Tabla comparativa de las 7 pruebas** (Resultado `OK`/`PARCIAL`/`FALLO`, tiempo total, turnos de modelo, capturas PNG usadas, tiempo modelo vs herramientas, motivo si falló).
2. **Comparativa directa frente a la línea base de `cua-driver 0.28.2`** (1 OK / 2 PARCIAL / 3 FALLO, 288 s, 13 capturas).
3. **Verificación de huella en reposo al acabar:** comprobar `pgrep -af "kessel|serve-stdio|ydotoold"` tras cerrar/terminar (objetivo: 0 procesos residentes).
4. **Veredicto honesto: GO / NO-GO** para `kessel` v1 y qué 2–3 detalles convendría pulir antes de pasar a v1.1 (MCP) y v2 (Windows).
