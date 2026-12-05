# HANDOFF downtify — 2026-09-18

Fork personal de Downtify (henriquesebastiao/downtify): descargador self-hosted de Spotify
(metadatos del embed de Spotify + audio de YouTube con yt-dlp; FastAPI + Vue; Docker).
Es el motor de descarga que consume `musica.vk23.com` (cliente en
`musica.vk23.com/servidor/src/clientes/downtify.ts`, usa SOLO `POST /api/download/url`,
`GET /api/queue`, `DELETE /api/queue`).

Guía técnica del repo: `CLAUDE.md` (vigente, coherente con el código). Este archivo es el estado.
No existen PLAN.md / PENDIENTES / BITACORA / ENTENDIMIENTO.md en este repo, ni TODO/FIXME en el código,
ni menciones de downtify en `DEV/PENDIENTES-25-AGOSTO.md` o `DEV/MANANA-2026-09-08.md`.

## Estado hoy (verificado 2026-09-18)

- Git: rama `main`, árbol limpio. HEAD `0ad1973` (2026-09-06). **2 commits sin pushear** a `origin/main`
  (`5557f1b`, `0ad1973`). 9 commits propios sobre upstream `1fcdb83` (v2.10.1): enlaces cortos `/s/{code}`,
  identidad de álbum vía MusicBrainz (`album.py`, `musicbrainz.py`), comando `retag`, backfill de letras,
  fallback lrclib search, letras sincronizadas embebidas en el tag, NetEase/QQ.
- Calidad local: `pytest` 420 passed · `ruff check` limpio · `ruff format --check` limpio · Vitest 11 passed.
- Producción: contenedor `downtify` en totolina, imagen `downtify:local-fix-short-links` (nombre rancio:
  contiene los 9 parches), Up 7 días. `https://spot.vk23.com/` (tailnet) y `http://totolina:8088/` → 200,
  `/api/version` = 2.10.1. El código desplegado coincide con HEAD (md5 de `lyrics.py` igual).
- Logs de prod, últimos 10 días: 22 líneas en total, 0 errores (solo un DeprecationWarning en `main.py:224`).
  O sea: **no ha habido ni una descarga desde el reinicio del ~11-sep**; los parches de sep-06 no tienen
  rodaje real en logs recientes.
- En el contenedor: yt-dlp 2026.6.9, ytmusicapi 1.12.1 (igual que `requirements.txt`), sin `fpcalc`
  (el rescate por huella AcoustID está inactivo, por diseño).

## Cómo correr / desplegar / verificar

- Local: `make run` (backend :8000) · `npm --prefix frontend run dev` · tests `uv run pytest -x -s -v` y
  `npm --prefix frontend test` · lint `make lint`.
- Retag de biblioteca (simulacro por defecto): `python main.py retag <ruta> [--apply] [--report f.json]
  [--no-musicbrainz] [--no-fingerprint] [--lyrics|--only-lyrics]`.
- Producción (totolina): compose real en `/srv/shared/apps/downtify/docker-compose.yml` (NO es el del repo).
  Volúmenes: `/srv/shared/apps/downtify/data -> /data`, `/srv/shared/media/musica/biblioteca -> /downloads`.
  Puerto 8088 -> 8000. La imagen se construye localmente en totolina desde este código y se etiqueta
  `downtify:local-fix-short-links`. El procedimiento exacto de build no está documentado en ningún lado:
  antes de redesplegar, leer ese compose y `docker image inspect` (accesos en `DEV/ACCESOS.md`).
- Verificar (solo lectura): `curl https://spot.vk23.com/api/version`; `ssh totolina docker logs --since 24h downtify`.
  Ojo: una llamada a `/api/download/url` baja música REAL a la biblioteca de Victor.

## Bugs abiertos (ninguno arreglado; este handoff solo los documenta)

Severidad media
1. **La identidad de álbum no se aplica al camino que usa musica.vk23.com** — `downtify/api.py:427-445`
   (`POST /api/download/url`) y `downtify/monitor.py:318` (auto-sync de playlists) llaman a
   `downloader.download` sin pasar por `album.canonicalize`; solo `_process_batch` (`api.py:478`) lo hace.
   Ejemplo: bajar un álbum por lote deja MBID + TDOR en sus pistas; bajar después otra pista del mismo álbum
   desde Música (o vía monitor) la deja sin MBID/TDOR, que es justo el caso que según los comentarios del
   propio código parte el álbum en dos en Navidrome. Verificado por lectura (no reproducido en prod).
2. **`musicbrainz.normalize` borra todo desde la palabra "with"/"ft"/"feat"** — `downtify/musicbrainz.py:156`.
   REPRODUCIDO: `normalize('With the Beatles') == ''`, `normalize('Stay With Me') == 'stay'`,
   `normalize('Die With A Smile') == 'die'`. Efectos: en `retag`, un álbum cuyo título empieza con "With"
   cae en `group_key -> single:<path>` (cada pista es su propio "álbum", nunca se unifica);
   `recording_for` puede asignar el MBID de "Stay" a "Stay With Me"; `_score` da 40 pts de título a álbumes distintos.
3. **El backfill de letras de `retag` solo consulta lrclib** — `main.py:369` llama
   `retag.apply_lyrics(candidates, rows)` sin `providers`, y el default es `['lrclib']` (`retag.py:610`).
   NetEase/QQ (commit `0ad1973`) nunca corren en el backfill, solo en descargas nuevas. Verificado por lectura.
4. **NetEase/QQ aceptan un candidato sin comprobar el título y, con duración conocida, sin exigir artista** —
   `downtify/lyrics.py:258-286` (`_rank`). Con duración, el artista solo desempata; cualquier resultado
   de la búsqueda difusa a ±8 s se acepta. Ejemplo: canción poco conocida "Home" de 3:30 sin letra en lrclib
   -> se incrusta la letra sincronizada de otra "Home" de 3:32. Sospecha por lectura (no reproducido; requiere red).
5. **Lotes grandes arrancan tarde por MusicBrainz** — `api.py:478` resuelve TODOS los álbumes del lote antes de
   la primera descarga; `musicbrainz.py` va a 1 req/s, 2-3 requests por álbum, con backoff de hasta 30 s.
   Una playlist de 300 pistas de ~250 álbumes = 5-15 min en "queued" sin progreso visible. Sospecha por lectura.

Severidad baja
6. `main.py` `_run_retag`: `--only-lyrics` ejecuta igual `retag.plan(...)` completo (con MusicBrainz) antes de
   las letras; usar `--no-musicbrainz` como rodeo. Verificado por lectura.
7. `lyrics.py:289` `_TIMESTAMP_RE` solo quita la primera marca: REPRODUCIDO
   `_split_lrc('[00:01.00][00:20.00]hola').plain == '[00:20.00]hola'` (líneas LRC con marcas repetidas).
8. `lyrics.py:337-341` `_first_stored`: si falla la petición del primer candidato hace `return None` en vez de
   probar al siguiente.
9. `spotify.py:_expand_short_link` (HEAD bloqueante, timeout 10 s) se ejecuta dentro del event loop en
   `api.py:462/685/816` y además se repite por cada `parse_spotify_url` del mismo enlace corto. Igual
   `_song_for_download` (sync, con red) dentro del endpoint async `api.py:427` (esto viene de upstream).
10. `album._apply_release`: `track_total` de MusicBrainz es la suma de todos los discos, así que en releases
    multi-disco queda `TRCK = n/<total global>`; y la fecha de MB (de esa edición concreta) pisa la de Spotify
    si es más precisa. Cosmético.

Cross-repo (el arreglo va en musica.vk23.com, no aquí)
11. `musica.vk23.com/servidor/src/clientes/downtify.ts` manda el cuerpo `{ "client_hints": {...} }`, pero
    `POST /api/download/url` declara un único `Body` no embebido, así que espera el dict de hints "pelado"
    (así lo manda el frontend propio, `frontend/src/model/api.js:58-63`). Resultado probable: los hints
    (track_number, album_track_total, release_date) se ignoran en silencio. Sospecha fuerte por lectura;
    no pude reproducir porque el venv no trae el cliente de pruebas de starlette.

## Pendientes vivos

IA sola
- P1. Respaldar en GitHub los 2 commits locales que ya corren en prod (`git push origin main`; según el flujo, lo hace Fable).
- P2. Arreglar bugs 1-3 con test (TDD): canonicalizar también en `/api/download/url` y en el monitor
  (reutilizando la caché sqlite de MusicBrainz), quitar `with` de la regex de `normalize`, pasar los
  providers efectivos al backfill.
- P3. Endurecer `_rank` de NetEase/QQ (exigir similitud de título; artista obligatorio o slack menor). Bug 4.
- P4. Documentar en `CLAUDE.md` el build/deploy real en totolina y renombrar el tag de imagen a algo veraz
  (p. ej. `downtify:fork-<sha>`). Corregir la mención a `docker/` en el layout.
- P5. `git fetch upstream` y revisar si hay release > 2.10.1; subir yt-dlp (2026.6.9 ya tiene >3 meses y es
  lo primero que rompe descargas). Requiere `make export` + rebuild + redeploy.
- P6. Borrar la rama local `fix/recognize-short-share-links` (ya contenida en main).
- P7. Avisar/arreglar en musica.vk23.com el bug 11 (forma del cuerpo de hints).
- P8. Bugs bajos 6-10 cuando se toque esa zona.

Necesita a Victor
- V1. Una descarga real de prueba (1 pista + 1 álbum por lote) tras cualquier redeploy, y mirar en Navidrome
  que el álbum no se parte y que la letra sigue la canción: escribe en su biblioteca real, así que es su decisión.
- V2. Decidir si se corre `retag --apply` (y `--lyrics`) sobre la biblioteca completa: reescribe tags de archivos
  que ya están en Navidrome. No hay evidencia en el repo de si ya se corrió ni con qué resultado.
- V3. (Opcional) Si quiere el rescate por huella: registrar una llave AcoustID (`DOWNTIFY_ACOUSTID_KEY`) y añadir
  `fpcalc` a la imagen.

Hechos / rancios: no hay docs de pendientes previos en este repo, así que nada que marcar como rancio, salvo el tag
de imagen `local-fix-short-links` y la línea `docker/` del layout en `CLAUDE.md`.

## Riesgos

- Código en producción sin respaldo remoto (2 commits solo en este disco).
- yt-dlp envejecido + cero descargas en 10 días: si YouTube cambió algo, nadie se ha enterado todavía.
- Los parches de sep-06 (identidad de álbum, NetEase/QQ) escriben tags en la biblioteca real; los bugs 1, 2 y 4
  producen metadatos/ letras incorrectas de forma silenciosa (sin error en logs).
- Deploy no documentado y compose de prod fuera del repo: un redeploy a ciegas puede cambiar puertos/volúmenes.
- Deriva contra upstream sin vigilar. MusicBrainz limita a 1 req/s: no paralelizar lookups.
- Sin secretos en archivos versionados (solo `.env.example`).

## Siguiente paso recomendado

1. Push de los 2 commits (P1).
2. Una sesión TDD corta para bugs 1, 2 y 3 (P2) + el fix cross-repo de hints (P7); `make lint` + `make test`.
3. Rebuild con tag veraz, redeploy en totolina, documentar el procedimiento (P4), y pedirle a Victor la descarga
   de prueba (V1) antes de considerar `retag --apply` sobre toda la biblioteca (V2).
