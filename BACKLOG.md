# Kessel: backlog

Casillas: `[x]` hecho, `[ ]` pendiente, `[~]` en marcha.

## v1.0.0 — cerrada (28 de diciembre de 2026)

Congelación de funciones y QA. Lo que entra en v1.0.0 está hecho y probado; lo demás pasa a v1.1.

- [x] 41 Restos de la 32 y la 33
  - [x] Atajos de una letra (Alt+letra, o N en Qt) ya no se saltan la pregunta
  - [x] `RiskGuard` pide permiso también ante «Aceptar» / «OK» en un diálogo destructivo (borrar, reemplazar, no guardar)
  - [x] Omarchy: escribir ya no dice que sí cuando no llega
  - [x] Omarchy: lista desplegable de Qt que se sale de la ventana (ya no dice que sí)
- [x] 42 Plugin de Omarchy empaquetado (`kessel.adapters.omarchy`, instalable con `kessel-omarchy-install`)
- [x] 43 Preparación de la publicación: versión 1.0.0, licencia MIT, metadatos PEP 621, instalación con `uv tool install` / `pipx`, ficha de patrocinio

## v1.1 — pendiente

Nada de esto bloquea v1.0.0.

- [~] 34 Pasos lentos
  - [~] Pulsar por texto en Designer (1,7 a 2,8 s) y búsquedas fallidas (1,4 a 1,7 s) *(optimizado en runner/OCR; falta medir en vivo)*
  - [~] Lectura de ventanas grandes de Qt (hasta 3,2 s) y el clic de 13,7 s *(optimizado D-Bus/PID/Parent/timeouts; falta reproducir en vivo)*
  - [x] Espera de pantalla quieta (siempre 1,7 a 2,7 s)
  - [x] Abrir Electron (4 a 12 s) y la espera agotada del Analizador de disco
- [x] 38 Electron: sin controles por defecto
  - [x] Pedir la accesibilidad de Chromium al abrir (solo apps Electron; un navegador se abre sin el indicador)
  - [x] Interruptores sin nombre; comprobar texto también en los controles
  - [x] Primera escritura en segundo plano *(paridad en Hyprland + `shows_written()` en X11/Hyprland; verificado en vivo en Hyprland en 0,35 s)*
- [x] 40 Avisos falsos y textos mal elegidos
  - [x] «Fallido» cuando sí abrió el aviso (Qt)
  - [x] Trozos de texto de la imagen en vez del control exacto
  - [x] Listas y casillas sin leer; mensajes engañosos
- [~] 13 Otros escritorios (KDE y GNOME: implementados, paridad v1.1 completa y 96 tests unitarios; falta QA en vivo)
  - [ ] KDE
  - [ ] GNOME
- [~] 18 Kessel para Windows
  - [ ] Preparar la máquina virtual de Windows
  - [~] Leer ventanas y controles *(driver `windows_uia` implementado con 38 tests unitarios con fakes; falta prueba en Windows real)*
  - [~] Pulsar y escribir *(Invoke/Toggle/Selection/Value + teclado con `shows_written()`; falta prueba en Windows real)*
  - [ ] Pruebas con aplicaciones reales
- [ ] 19 Webs 3D en la pantalla del bot
  - [ ] Ver si se le puede dar acceso a la GPU
  - [ ] Probar con una web 3D real
- [~] 20 Hyprland de pruebas desechable (bloqueado por Aquamarine sin DRM)
  - [x] Averiguar si arranca sin pantalla *(Hyprland 0.57.2 / Aquamarine 0.16 aborta con `CBackend::create() failed!` sin DRM propio; harness listo en `tests/e2e/headless_hyprland.py`)*
  - [ ] Abrir una ventana y manejarla con Kessel
  - [ ] Repetir los 25 lotes de comparación
- [ ] Optimizaciones de velocidad (ver tarea 34)

## Historial (hecho)

## Poner en uso lo que ya está hecho
Lo de hoy está subido, pero cada programa sigue con la versión que cargó al arrancar.
- [x] 14 Cargar la versión nueva en Antigravity y Hermes
  - [x] Actualizar el código en la máquina de desarrollo
  - [x] Recargar Antigravity
  - [x] Reiniciar Hermes
  - [x] Comprobar que los dos usan la versión nueva
- [x] 15 Cargar la versión nueva en Mint
  - [x] Elegir un momento en que no corte ninguna conversación
  - [x] Relanzar Kessel
  - [x] Comprobar que usa la versión nueva
- [x] 16 Que Kessel trabaje siempre en la pantalla del bot en Mint
  - [x] Decisión: siempre en la pantalla del bot
  - [x] Cambiar el ajuste
  - [x] Cerrar un hueco: con la pantalla del bot apagada, Kessel aún ve el escritorio real
  - [x] Que encuentre la pantalla del bot aunque se encienda después que Kessel
  - [x] Que pueda usar el escritorio real, pero solo cuando se pida
  - [x] Comprobar que no toca el escritorio real
  - [x] Prueba corta en la máquina de desarrollo y subirlo
- [x] 17 Unificar las instrucciones de Kessel de la máquina de desarrollo y del proyecto
  - [x] Comparar las dos versiones
  - [x] Revisar las diferencias y elegir
  - [x] Dejar una sola versión en los dos sitios

## Probar con aplicaciones reales
Todo en Mint.
- [x] 11 Aplicaciones de escritorio de Linux Mint
  - [x] Editor de texto (xed)
  - [x] Calculadora
  - [x] Gestor de archivos (Thunar)
  - [x] LibreOffice Writer
  - [x] Lector de PDF (Xreader)
  - [x] Configuración
  - [x] Informe con capturas y lista de fallos
- [x] 12 Otras familias de aplicaciones
  - [x] Qt
  - [x] GTK4
  - [x] Electron

## Fallos vistos en las aplicaciones de Mint
Encontrados el 28 de diciembre en la tarea 11.
- [x] 24 Pedir permiso antes de perder datos
  - [x] «Reemplazar» un archivo que ya existe
  - [x] «Cerrar sin guardar» y «No guardar»
  - [x] Que «Reemplazar todo» en un texto siga sin preguntar
- [x] 25 Leer los botones de los avisos sin título (xed y LibreOffice)
  - [x] Encontrar el aviso aunque su título no coincida
  - [x] Ver los botones de color con letra blanca cuando solo hay imagen
- [x] 26 Pulsa otra cosa cuando la lista está desplazada
  - [x] Thunar: la fila tapada por la cabecera
  - [x] Xreader: las miniaturas de las páginas
- [x] 27 «Borrar y escribir» abre otra ventana en LibreOffice en español
- [x] 28 Avisar cuando la lectura deja fuera lo principal
  - [x] Archivos de Thunar en la vista de iconos
  - [x] Página de Writer y de Xreader
  - [x] Resultado de la Calculadora (da por fallido un 56 que está en pantalla)
  - [x] Paneles de Configuración
- [x] 29 Los menús cerrados de LibreOffice llenan la lista de controles
  - [x] Quitar los que no tienen sitio en la pantalla (151 de 228)
  - [x] Mostrar los archivos en sus ventanas de abrir y guardar
- [x] 30 Decir qué es cada casilla y cada botón de icono
  - [x] Casillas «Buscar» y «Reemplazar» de xed
  - [x] Botones de icono: usar su descripción
  - [x] Decir si una opción está marcada o desactivada
  - [x] Avisar si se escribe donde no hay ninguna casilla
- [x] 31 Detalles menores
  - [x] Un archivo llamado «borrar.txt» pide permiso solo por seleccionarlo
  - [x] El primer clic en «Guardar» se pierde si hay sugerencias abiertas
  - [x] Buscar un texto también en los controles, no solo en la imagen

## Fallos vistos en Qt, GTK4 y Electron
Encontrados el 28 de diciembre en la tarea 12.
Regla para todos: medir antes y después; un arreglo que frene leer, pulsar o escribir no entra.
- [x] 32 Qt: pedir permiso antes de perder datos
  - [x] «No» en «¿Guardar los cambios?» (Linguist)
  - [x] Intro con «Reemplazar» delante sobrescribe sin preguntar
  - [x] «Cancelar» pide permiso porque la lectura lo junta con «Cerrar sin guardar»
- [x] 33 Dice que escribió y no escribió (ñ, € y saltos de línea; también en xed)
  - [x] Reproducirlo y encontrar la causa
  - [x] Que no se pierda o que avise; que no bloquee Electron
- [x] 35 GTK4: no ve los controles
  - [x] Ventanas sin título con sombra
  - [x] Tope de 350 elementos (Calendario: 1 de 233 controles)
  - [x] No recordar 24 horas una lectura vacía (también Electron)
- [x] 36 GTK4: pulsa fuera o no puede pulsar
  - [x] Posiciones estiradas por la sombra de la ventana
  - [x] Casillas y filas sin acción
  - [x] Botones de menú repetidos; opciones, filas e iconos sin nombre
- [x] 37 Qt: posiciones erróneas y controles que no se ven
  - [x] Posiciones dentro de los paneles de Designer
  - [x] Paneles ocultos y listas desplegables cerradas
  - [x] Opciones de una lista abierta que sobresale de la ventana
- [x] 39 Al abrir, se queda con otra ventana o abre otra aplicación
  - [x] Ventana de otro programa (depósito de claves)
  - [x] «flatpak» abre Bitwarden

## Tanda 4: fallos en aplicaciones de escritorio
Los cuatro fallos conocidos de esta tanda. Se arreglan en una pantalla invisible (Xvnc).
- [x] 1 Las ventanas oscuras tardan demasiado en darse por abiertas
  - [x] Reproducirlo y medirlo (xed en oscuro y maximizado: 12,1 segundos)
  - [x] Escribir una prueba que falle
  - [x] Arreglarlo sin confundir una pantalla de carga con la ventana real (ahora 1,2 segundos)
  - [x] Comprobarlo en Omarchy
  - [x] Subirlo
- [x] 2 No avisa cuando parte de la ventana queda fuera de la pantalla
  - [x] Reproducirlo
  - [x] Decidir qué hace: recolocar la ventana dentro de la pantalla y avisar
  - [x] Escribir una prueba que falle y arreglarlo
  - [x] Comprobarlo en Omarchy
  - [x] Subirlo
- [x] 3 Tras pulsar una tecla, a veces lee lo que había antes
  - [x] Reproducirlo y medir cuánto tarda la aplicación en cambiar
  - [x] Escribir una prueba que falle
  - [x] Arreglarlo sin añadir esperas fijas
  - [x] Comprobarlo en Omarchy
  - [x] Subirlo
- [x] 4 Se pierde la imagen copiada al escribir caracteres especiales
  - [x] Reproducirlo con una imagen en el portapapeles
  - [x] Escribir una prueba que falle
  - [x] Guardar y devolver cualquier contenido, no solo texto
  - [x] Comprobarlo en Omarchy
  - [x] Subirlo

## Leer y confirmar mejor
Mejoras, no averías. Las dos primeras se hicieron junto con la tanda 4.
- [x] 5 Tablas enormes desplazadas hacia la mitad
  - [x] Comprobar si de verdad faltan las filas visibles
  - [x] Pedir a la aplicación las filas que se ven, no las primeras
  - [x] Comprobar que no se vuelve lento
  - [x] Probarlo en Omarchy y subirlo
- [x] 6 Menús del botón derecho
  - [x] Ver cómo los publican las aplicaciones
  - [x] Leerlos como controles
  - [x] Comprobar que «Eliminar» sigue pidiendo confirmación
  - [x] Probarlo en Omarchy y subirlo
- [x] 7 Confirmar antes los cambios pequeños (ahora unos 5 segundos)
  - [x] Medir cuándo se puede confirmar antes sin equivocarse
  - [x] Decidir entre rapidez y seguridad
  - [x] Aplicarlo y comprobarlo en Omarchy
- [x] 8 Leer mejor números y unidades (ahora localiza el 82 %)
  - [x] Probar ampliar la imagen o una segunda lectura solo de números
  - [x] Medir acierto y tiempo en las dos máquinas
  - [x] Aplicarlo solo si no frena la lectura
- [x] 9 Los emojis escritos en Brave llegan como otro carácter
  - [x] Buscar la causa
  - [x] Arreglarlo o dejarlo documentado como límite
- [x] 10 Proteger también en Omarchy cuando hay un diálogo delante
  - [x] Ver si Hyprland informa de los diálogos
  - [x] Llevar allí la protección que ya hay en Mint
  - [x] Comprobarlo en Omarchy
- [x] 21 «Mover a la papelera» y «Suprimir» no piden confirmación
  - [x] Añadirlas como acciones peligrosas y probarlo
- [x] 22 Un árbol desplegado enorme deja sin leer las tablas de esa aplicación
  - [x] Reproducirlo y arreglarlo
- [x] 23 En programas Qt, lo que se escribe justo tras pulsar un botón de un diálogo cae en el diálogo
  - [x] Esperar a que el botón actúe (tarda 100 ms), como ya se hace con GTK4
  - [x] Probarlo en Omarchy y subirlo

## Tanda 3: ver y leer bien
Terminada el 27 de diciembre. Probada en vivo en Omarchy: los 25 lotes de comparación hacen lo mismo que antes.
- [x] T24 Detectar los cambios pequeños
  - [x] Encontrar la causa: medía la media de toda la ventana
  - [x] Tomar la referencia antes del clic, no después
  - [x] Evitar el segundo clic por error en ventanas estrechas
  - [x] Comprobarlo en Omarchy y con OrcaSlicer
- [x] T25 Leer la pantalla en español
  - [x] Instalar el idioma español
  - [x] Medir inglés, español y la mezcla
  - [x] Dejar solo español: localiza el 99,6 % de los textos, antes el 73 %
- [x] T26 Ver menús, celdas, iconos y cabeceras
  - [x] Añadir los controles que faltaban
  - [x] Limitar las celdas para que no tapen a los botones
  - [x] Leer también el texto cuando la ventana casi no da controles

## Tanda 2: no pulsar donde no debe
Terminada el 27 de diciembre. Las pruebas con aplicaciones reales han pasado a la tarea 11.
- [x] T22a Pedir confirmación según lo que encuentra, no según lo que se pidió
- [x] T22b Corregir el desfase de los clics bajo la barra de título (Mint)
- [x] T22c Seguir los diálogos abiertos y no escribir detrás de ellos (Mint)
- [x] T22d No tomar un texto largo por un botón peligroso
- [x] T23 Teclado propio en Omarchy: Inicio, Fin, Borrar y Ctrl+A ya funcionan

## Tanda 1: Linux Mint y navegador
Terminada el 27 de diciembre.
- [x] T18 Elegir solo la pantalla correcta en Mint
- [x] T19 Maximizar ventanas en Mint y quitar tropiezos en webs
- [x] T20 Botón en el panel de Mint para el navegador
- [x] T21 Pulsar solo la palabra pedida, nunca a ojo

## La base de Kessel
Construida entre el 26 y el 27 de diciembre.
- [x] T1 Cimientos y núcleo independiente del sistema
- [x] T2 Leer ventanas en Omarchy
- [x] T3 Pulsar y escribir con seguridad
- [x] T4 Capturas para aplicaciones que no dan información
- [x] T5 Conexión con Hermes
- [x] T6 Pruebas completas desde un agente (Hermes)
- [x] T7 Separar lo común a todos los Linux
- [x] T8 Soporte para X11 (Mint y pantalla del bot)
- [x] T9 Conexión con la pantalla del bot
- [x] T10 Programar KDE y GNOME (falta probarlos: tarea 13)
- [x] T11 Servidor para otros agentes
- [x] T12 Paquete para Antigravity y Claude Code
- [x] T13 Leer texto en pantalla y ejecutar varios pasos seguidos
- [x] T14 Esperar a un texto o a una ventana
- [x] T15 Manejar webs directamente en el navegador
- [x] T16 Señal visual de dónde está pulsando
- [x] T17 Abrir webs sin capturas
