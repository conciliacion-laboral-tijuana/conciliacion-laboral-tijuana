# Asistente de demandas (DeepSeek)

Apoyo con un modelo de lenguaje para dos tareas del área de demandas:

1. **Redactar los hechos.** Propone un borrador del capítulo de hechos a partir
   de lo capturado y del relato del asesor.
2. **Completar los datos.** Detecta lo que falta (`expedientes/demanda_estado.py`),
   pregunta por ello y propone el valor de cada campo.

El asistente **no sustituye al abogado ni al motor de redacción**. El escrito
que se presenta lo sigue armando `expedientes/redaccion`, que es determinista y
el único que conoce el estándar del despacho. La demanda no cambia porque el
modelo “opine”: cambia cuando el abogado aplica una propuesta y esa propuesta
pasa por la misma validación que la captura manual.

## Qué no hace (a propósito)

- **No inventa importes.** Los montos salen del cálculo aprobado
  (`HojaPrestaciones` + `core/laboral`). Sin cálculo aprobado, el asistente no
  recibe cifras y tiene prohibido darlas.
- **No elige la estrategia.** Tipo de separación, acción del artículo 48 LFT y
  confirmación del IMSS son decisiones del abogado: el asistente las explica,
  pero no propone un valor para ellas (`asistente_ia.CAMPOS` no las incluye).
- **No inventa jurisprudencia.** El apartado de tesis se sigue capturando a mano
  en el espacio *Jurisprudencia*.
- **No guarda nada solo.** Cada propuesta se pinta en una tarjeta con su botón
  *Aplicar*; hasta que el abogado no lo pulsa, no se escribe en la base.

## Cómo se habilita

El asistente queda apagado hasta que el servidor tenga una clave de DeepSeek:

```bash
# .env
DEEPSEEK_API_KEY=sk-...
```

| Variable | Default | Para qué |
|---|---|---|
| `DEEPSEEK_API_KEY` | vacío | Clave de la cuenta. Sin ella, la pestaña se muestra pero no consulta. |
| `DEEPSEEK_BASE_URL` | `https://api.deepseek.com` | Se puede apuntar a un proxy propio. |
| `DEEPSEEK_MODEL` | `deepseek-chat` | Modelo a usar. |
| `DEEPSEEK_TIMEOUT` | `45` | Segundos de espera por respuesta. |
| `DEEPSEEK_MAX_TOKENS` | `1600` | Tope de la respuesta. |
| `DEEPSEEK_MAX_CONSULTAS_HORA` | `40` | Tope por usuario y hora. `0` lo desactiva. |

En Railway: *Variables → New Variable* → `DEEPSEEK_API_KEY`. Al reiniciar el
servicio, la pestaña **Asistente IA** deja de decir «sin configurar».

## Privacidad

Cuando el despacho configura la clave, el contexto del expediente abierto
(nombre, CURP, nacionalidad, ciudad, puesto, salario, fechas, jornada, patrón,
domicilios, relato del asesor y el texto actual del borrador) se envía a la API
de DeepSeek para generar la respuesta.

Lo que **no** se manda: teléfono, correo, WhatsApp, RFC, documentos, comprobantes
ni datos de otros expedientes. El contexto se arma en
`asistente_ia._datos_legibles()` y sólo incluye las claves de
`asistente_ia.CAMPOS`.

Es un servicio de terceros: el despacho decide si lo habilita y debe avisarlo a
sus clientes en su aviso de privacidad.

## Cómo se usa

En el expediente → **Demanda** → pestaña **Asistente IA**.

- **Lo que falta** (panel derecho): cada pendiente enlaza al campo que lo
  completa, igual que los huecos del documento.
- **Atajos**: «¿Qué me falta?», «Redactar los hechos», «Revisar el documento» y
  «Si alegan renuncia».
- El chat conserva el hilo de la conversación (últimos 10 mensajes).
- Las respuestas traen:
  - **Propuestas de datos**: tarjeta con etiqueta, valor y motivo; botones
    *Aplicar*, *Descartar* y *Aplicar todas*.
  - **Borrador de hechos**: texto listo para el capítulo 5; el botón *Usar como
    circunstancias del despido* lo guarda en `Cliente.circunstancias_despido`,
    que el motor ya inserta como último hecho del relato.
- Al aplicar, la pantalla se recarga para refrescar el semáforo y el documento.

Todo lo aplicado se puede corregir después en los espacios **Datos** y
**Estrategia**, como cualquier otro dato.

## Seguridad y validación

- El endpoint de consulta exige sesión, permiso de generar documentos y respeta
  el aislamiento por rol (`get_expedientes_queryset`).
- El endpoint de aplicar **vuelve a validar** cada valor en el servidor
  (`asistente_ia.normalizar_valor`): fechas `AAAA-MM-DD`, horas `HH:MM`, montos
  sin símbolos, booleanos y opciones cerradas.
- Sólo se aceptan campos de `asistente_ia.CAMPOS`; un campo inventado por el
  modelo o manipulado desde el navegador se descarta.
- La escritura usa `_validar_captura_demanda`, la misma ruta de la captura
  manual: unicidad de CURP, fechas coherentes y salario mayor que cero se
  comprueban igual.
- El tope por hora (`DEEPSEEK_MAX_CONSULTAS_HORA`) evita que un bucle del
  navegador consuma la cuenta.
- La clave nunca llega al navegador ni se escribe en los logs; los errores del
  proveedor se registran sólo con su código HTTP.

## Arquitectura

```
expedientes/asistente_ia.py          Cliente DeepSeek, prompts, contexto,
                                     validación y limpieza de la respuesta.
expedientes/views.py
  demanda_asistente_ia_mensaje       POST consulta → JSON (no guarda nada).
  demanda_asistente_ia_aplicar       POST propuestas → guarda lo aprobado.
templates/expedientes/_espacio_asistente.html   Pestaña, chat y panel.
static/js/asistente_ia.js            Conversación, tarjetas y «Aplicar».
config/settings.py                   DEEPSEEK_* (apagado por defecto).
```

El espacio se agregó a `demanda_estado.ESPACIOS` y la vista de la demanda lo
trata como un quinto espacio; no toca el motor de redacción ni el cálculo.

## Pruebas

```bash
.venv/Scripts/python.exe manage.py test expedientes.tests_asistente_ia \
    --settings=config.settings_test
```

49 pruebas: configuración, campos permitidos, validación de fechas/horas/montos,
limpieza de la respuesta del modelo, contexto sin datos de contacto, permisos,
tope por hora y la pantalla. No llaman a DeepSeek: el proveedor se simula con
`patch('expedientes.asistente_ia._pedir_a_deepseek')`.

## Límites conocidos

- El modelo puede equivocarse en la redacción o en la interpretación de un
  dato. Por eso todo se revisa y se aprueba.
- No hay streaming: la respuesta llega completa (una consulta = una llamada).
- El hilo de la conversación vive en el navegador; al recargar se pierde.
- Sin conexión a `api.deepseek.com` la consulta falla con un mensaje claro, pero
  la captura manual y la descarga de la demanda siguen funcionando.
