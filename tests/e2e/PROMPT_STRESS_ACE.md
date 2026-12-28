# Batería de Estrés («Puteo» real) — `kessel` v1 tras arreglos T6b

> Seguimos en esta misma sesión. `kessel` acaba de recibir 5 arreglos (detección de oclusión `window_occluded`, resolución automática de coordenadas de ventana/globales, restauración fiable de portapapeles largo, `--idle-timeout 60` para 0 MB en reposo, y detección de apps híbridas sin etiquetas como slicers).
> **Objetivo ahora:** sacar a `kessel` de las recetas cómodas y **putearlo en tareas reales y distintas**, buscando dónde se rompe de verdad y midiendo el tiempo con rigor (evita turnos redundantes, `skill_view` repetidos y esperas innecesarias).

## Reglas duras (obligatorias)
1. **Cero cambios de configuración ni acciones externas/destructivas:** NO toques `~/.config/`, `~/.hermes/`, nunca compres, nunca publiques ni borres archivos.
2. **NO toques el `orca-slicer` de JC en el escritorio 9** ni sus ventanas abiertas (Antigravity, Brave en ws 3). Abre tus ventanas de prueba en un escritorio vacío y ciérralas todas al terminar sin guardar cambios.
3. **Honestidad estricta:** marca cada prueba `OK`, `PARCIAL` o `FALLO` solo tras **verificar el resultado real**. Si `kessel` falla, te confunde o te obliga a dar rodeos con terminal, anótalo tal cual sin maquillarlo.
4. Tienes permiso expreso para `delivery_mode="foreground"` cuando una acción lo requiera.

---

## Batería de estrés (5 pruebas distintas, cero recetas previas)

### S1 — Slicer 3D real (`prusa-slicer` + un STL de prueba)
- Abre `/usr/bin/prusa-slicer` en un escritorio vacío (sin pasar el STL por argumento si puedes abrirlo desde la UI; si el diálogo de archivo falla con `computer_use`, documéntalo como fallo/parcial y prueba entonces abriendo `prusa-slicer <archivo.stl>` para evaluar al menos el laminado).
- Comprueba qué devuelve `computer_use(mode="som")` en PrusaSlicer (debe detectar app híbrida si hay controles sin etiqueta y adjuntar captura visual automáticamente).
- **Lamina la pieza** con el perfil que esté abierto usando `computer_use` (botón Slice / Laminar o atajo) y **verifica el resultado real del laminado** (tiempo estimado de impresión, gramos/metros de filamento o vista previa de capas visible).
- Cierra PrusaSlicer sin guardar el proyecto.

### S2 — GitHub en Brave Origin (app web moderna compleja)
- En una ventana nueva de Brave Origin, abre `https://github.com/NousResearch/hermes-agent`.
- Usando `computer_use`: entra en la pestaña **Issues**, escribe `wayland` en el buscador/filtro de issues, envía la búsqueda y verifica leyendo el título real de los 2 primeros resultados (o el mensaje real si hay 0 resultados).

### S3 — Web pesada con cookies y DOM dinámico (`printables.com` o `amazon.es`)
- En una ventana nueva de Brave Origin, abre `https://www.printables.com` (si pide login o falla la red, usa `https://www.amazon.es`).
- Usando `computer_use`: gestiona el banner de cookies si aparece, busca `voron` (o `cable usb c` en Amazon), aplica al menos **un filtro u ordenación** (p. ej. por descargas/valoración o precio) y verifica leyendo el título real del primer resultado (**NUNCA compres ni inicies sesión**).

### S4 — Navegación + scroll + lectura en otra web (`news.ycombinator.com`)
- Abre `https://news.ycombinator.com` en Brave Origin.
- Haz **scroll real hacia abajo** con `computer_use`, pulsa en un enlace de comentarios o artículo visible tras el scroll y verifica que la URL/título cambió y el contenido cargó.

### S5 — Verificación directa de los arreglos críticos de T6b
- **S5a (Oclusión):** con una ventana visible detrás de Hermes (`special:scratchpad` encima), pide `computer_use(action="capture", mode="vision")` de la ventana tapada y comprueba que devuelve `window_occluded` en vez de una foto de Hermes mal etiquetada.
- **S5b (Portapapeles largo):** guarda en el portapapeles un texto de prueba de >5.000 caracteres con `wl-copy`, escribe un texto corto en un campo web de Brave Origin usando `computer_use` en `foreground`, y verifica con `wl-paste` que tu texto largo de >5.000 caracteres **sigue intacto** al terminar (luego limpia tu texto de prueba).

---

## Informe final esperado
1. **Tabla de las 5 pruebas (S1–S5):** Resultado (`OK`/`PARCIAL`/`FALLO`) | Tiempo total | Turnos | PNGs | Modelo vs herramientas | Dónde sufrió o falló `kessel`.
2. **Lista cruda de roturas reales** encontradas al «putear» la herramienta (apps híbridas wxWidgets/OpenGL, diálogos de archivos, banners de cookies, scroll, foco, coordenadas).
3. **Veredicto honesto:** ¿sigue siendo **GO** fuera de las recetas de laboratorio, o qué pieza falta para que sea realmente fiable en uso real diario?
