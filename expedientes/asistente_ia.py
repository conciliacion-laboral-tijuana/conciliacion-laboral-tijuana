"""Asistente de demandas con DeepSeek.

El asistente NO redacta el escrito que se presenta: eso lo sigue haciendo el
motor determinista de `expedientes.redaccion`, que es el único que conoce el
estándar del despacho y el único que puede poner importes (siempre del cálculo
aprobado). Lo que hace este módulo es *apoyar al abogado*:

  1. responder dudas sobre el caso con el contexto del expediente,
  2. señalar los datos que faltan (`demanda_estado`) y preguntar por ellos,
  3. proponer valores para esos campos, y
  4. proponer un borrador del relato de los hechos.

Nada de lo que propone se guarda solo: la pantalla muestra cada propuesta y el
abogado decide si la aplica. Al aplicarla se usa la MISMA validación que la
captura manual (`views._validar_captura_demanda`), no una ruta paralela.

Reglas que el módulo hace cumplir aunque el modelo las ignore:

  * sólo se aceptan campos de `CAMPOS` (nunca un campo arbitrario del modelo),
  * las decisiones jurídicas (tipo de separación, acción del art. 48, IMSS) no
    se proponen: son del abogado,
  * fechas, horas y montos se validan antes de ofrecerlos,
  * sin `DEEPSEEK_API_KEY` no se llama a ningún servicio externo.

El texto del expediente (nombre, CURP, salario, etc.) viaja al proveedor del
modelo cuando el despacho configura la clave. Ver docs/ASISTENTE_DEMANDAS.md.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.request
from datetime import date, datetime
from decimal import Decimal

from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)


class AsistenteNoConfigurado(Exception):
    """No hay clave de API configurada: no se puede consultar al modelo."""


class AsistenteError(Exception):
    """El proveedor falló o devolvió algo que no se puede usar."""

    def __init__(self, mensaje, estado=None):
        super().__init__(mensaje)
        self.mensaje = mensaje
        self.estado = estado


# ─── Campos que el asistente puede proponer ─────────────────────────────────
#
# Sólo datos del caso, nunca decisiones jurídicas. La clave es el nombre del
# campo del formulario (`ClienteForm`), que es el que entiende la validación de
# la captura. La etiqueta se muestra en la tarjeta de la propuesta.
#
# `tipo` decide cómo se valida el valor:
#   texto       → texto libre
#   fecha       → AAAA-MM-DD
#   hora        → HH:MM
#   monto       → cantidad en pesos (sólo números y punto decimal)
#   booleano    → true/false
#   opcion      → uno de `opciones`

CAMPOS = {
    'nombre': {'etiqueta': 'Nombre completo del actor', 'tipo': 'texto'},
    'curp': {'etiqueta': 'CURP', 'tipo': 'texto'},
    'nacionalidad': {'etiqueta': 'Nacionalidad', 'tipo': 'texto'},
    'ciudad': {'etiqueta': 'Ciudad de contratación', 'tipo': 'texto'},
    'puesto': {'etiqueta': 'Puesto desempeñado', 'tipo': 'texto'},
    'actividades': {'etiqueta': 'Actividades desempeñadas', 'tipo': 'texto'},
    'salario': {'etiqueta': 'Salario mensual', 'tipo': 'monto'},
    'fecha_ingreso': {'etiqueta': 'Fecha de ingreso', 'tipo': 'fecha'},
    'fecha_salida': {'etiqueta': 'Fecha de separación', 'tipo': 'fecha'},
    'dias_trabajo': {'etiqueta': 'Días de trabajo', 'tipo': 'texto'},
    'dia_descanso': {'etiqueta': 'Día de descanso', 'tipo': 'texto'},
    'horario_entrada': {'etiqueta': 'Hora de entrada', 'tipo': 'hora'},
    'horario_salida': {'etiqueta': 'Hora de salida', 'tipo': 'hora'},
    'empresa': {'etiqueta': 'Nombre comercial del patrón', 'tipo': 'texto'},
    'empresa_razon_social': {'etiqueta': 'Razón social del patrón', 'tipo': 'texto'},
    'empresa_calle': {'etiqueta': 'Calle del domicilio del patrón', 'tipo': 'texto'},
    'empresa_numero': {'etiqueta': 'Número del domicilio del patrón', 'tipo': 'texto'},
    'empresa_colonia': {'etiqueta': 'Colonia del domicilio del patrón', 'tipo': 'texto'},
    'empresa_cp': {'etiqueta': 'Código postal del patrón', 'tipo': 'texto'},
    'modalidad_despido': {
        'etiqueta': 'Modalidad de la separación', 'tipo': 'opcion',
        'opciones': ('verbal', 'escrito'),
    },
    'hora_despido': {'etiqueta': 'Hora de la separación', 'tipo': 'hora'},
    'despido_lugar': {'etiqueta': 'Lugar donde ocurrió la separación', 'tipo': 'texto'},
    'despido_comunicado_por': {'etiqueta': 'Quién comunicó la separación', 'tipo': 'texto'},
    'despido_persona_puesto': {
        'etiqueta': 'Puesto de quien comunicó la separación', 'tipo': 'texto',
    },
    'despido_frase': {'etiqueta': 'Qué le dijeron al separarlo', 'tipo': 'texto'},
    'despido_documento_motivo': {
        'etiqueta': 'Causa que consigna el documento de separación', 'tipo': 'texto',
    },
    'hubo_documento_despido': {
        'etiqueta': '¿Se entregó aviso escrito de la separación?', 'tipo': 'booleano',
    },
    'testigos': {'etiqueta': 'Testigos de los hechos', 'tipo': 'texto'},
    'documentos_prueba': {'etiqueta': 'Documentos con los que se cuenta', 'tipo': 'texto'},
    'circunstancias_despido': {
        'etiqueta': 'Circunstancias del despido (texto libre)', 'tipo': 'texto',
        'maximo': 3000,
    },
    'descripcion_hechos': {
        'etiqueta': 'Relato del asesor (referencia)', 'tipo': 'texto',
        'maximo': 5000,
    },
}

# Campos que un POST de «aplicar propuestas» puede guardar. `descripcion_hechos`
# no está en el acordeón, así que se guarda aparte en la vista.
CAMPOS_APLICABLES = frozenset(CAMPOS)

_MAX_PROPUESTAS = 8
_MAX_HISTORIAL = 10
_MAX_MENSAJE = 4000
_MAX_TEXTO = 5000
# El escrito completo cabe entero en el contexto de DeepSeek; el tope sólo evita
# mandar un documento absurdamente largo.
_MAX_DOCUMENTO = 24000


# ─── Configuración ──────────────────────────────────────────────────────────

def disponible() -> bool:
    """¿Hay clave configurada para consultar el modelo?"""
    clave = (getattr(settings, 'DEEPSEEK_API_KEY', '') or '').strip()
    return bool(clave) and not clave.lower().startswith('tu_')


def modelo() -> str:
    return getattr(settings, 'DEEPSEEK_MODEL', 'deepseek-chat') or 'deepseek-chat'


def _base_url() -> str:
    return (getattr(settings, 'DEEPSEEK_BASE_URL', '') or 'https://api.deepseek.com').rstrip('/')


def _timeout() -> int:
    try:
        return max(5, int(getattr(settings, 'DEEPSEEK_TIMEOUT', 45)))
    except (TypeError, ValueError):
        return 45


# ─── Contexto del expediente ────────────────────────────────────────────────

def _legible(valor):
    """Convierte fechas, Decimal y listas a algo que el modelo entienda."""
    if valor is None:
        return ''
    if isinstance(valor, (date, datetime)):
        return valor.isoformat()
    if isinstance(valor, Decimal):
        return str(valor)
    if isinstance(valor, (list, tuple)):
        return ', '.join(str(v) for v in valor)
    return str(valor)


def _recortar(texto, limite):
    texto = (texto or '').strip()
    if len(texto) <= limite:
        return texto
    return texto[:limite].rstrip() + '…'


def _datos_legibles(expediente) -> dict:
    """Sólo los campos del caso que el asistente necesita, no todo el cliente.

    Minimizar lo que sale del despacho: nada de teléfonos, correos ni documentos.
    """
    cliente = expediente.cliente
    datos = {}
    for campo in CAMPOS:
        try:
            valor = getattr(cliente, campo)
        except AttributeError:  # un campo que ya no existe: se omite
            continue
        texto = _legible(valor)
        if texto:
            datos[campo] = _recortar(texto, 1200)
    if cliente.descripcion_hechos:
        datos['descripcion_hechos'] = _recortar(cliente.descripcion_hechos, 3000)
    if getattr(cliente, 'genero', ''):
        datos['genero'] = cliente.genero
    return datos


def _importes_aprobados(calculo) -> dict:
    """Conceptos con monto del cálculo ya aprobado (vacío si no lo está)."""
    if not isinstance(calculo, dict) or not calculo.get('success'):
        return {}
    importes = {}
    for clave, valor in calculo.items():
        if isinstance(valor, dict) and valor.get('monto') not in (None, ''):
            importes[clave] = _legible(valor.get('monto'))
    if calculo.get('total') not in (None, ''):
        importes['total'] = _legible(calculo.get('total'))
    return importes


def contexto_de(expediente, estado=None, calculo_listo=False) -> dict:
    """Contexto compacto y explícito que se le manda al modelo."""
    from . import demanda_estado
    from .redaccion import datos_de_expediente, generar_texto_completo

    datos_motor = datos_de_expediente(expediente)
    datos = _datos_legibles(expediente)
    if estado is None:
        estado = demanda_estado.estado(
            expediente, calculo_listo=calculo_listo, datos=datos_motor)
    pendientes = []
    resumen = {}
    if estado:
        resumen = estado.get('resumen') or {}
        for requisito in estado.get('pendientes', []):
            pendientes.append({
                'etiqueta': requisito['etiqueta'],
                'obligatorio': bool(requisito.get('obligatorio')),
                'decision': bool(requisito.get('decision')),
                'capitulo': requisito.get('capitulo') or '',
                'ayuda': requisito.get('ayuda') or '',
                'campos': list(requisito.get('campos') or ()),
            })

    try:
        from .demanda_generator import calculo_para_demanda
        calculo = calculo_para_demanda(expediente)
    except Exception:  # el cálculo no puede tumbar la consulta
        logger.exception('No se pudo armar el cálculo para el asistente')
        calculo = {}

    documento = ''
    try:
        documento = generar_texto_completo(
            datos_motor, calculo, expediente.tipo_despido or 'injustificado')
    except Exception:
        logger.exception('No se pudo armar el texto de la demanda para el asistente')

    # El escrito completo ronda las 20 000 letras: se manda entero mientras
    # quepa. Si se recorta, se avisa en el propio texto para que el modelo no
    # confunda el corte con el final del capítulo (decía «los hechos quedan
    # truncados» cuando en realidad era el contexto).
    if len(documento) > _MAX_DOCUMENTO:
        documento = (documento[:_MAX_DOCUMENTO].rstrip()
                     + '\n\n[… texto recortado por espacio; el escrito continúa …]')

    return {
        'expediente': expediente.numero,
        'tipo_separacion': expediente.get_tipo_despido_display(),
        'calculo_aprobado': bool(calculo_listo),
        'importes_aprobados': _importes_aprobados(calculo) if calculo_listo else {},
        'datos_capturados': datos,
        'faltantes': pendientes,
        'resumen_estado': resumen,
        'documento_actual': documento,
    }


# ─── Prompts ────────────────────────────────────────────────────────────────

def _lista_campos() -> str:
    lineas = []
    for campo, info in CAMPOS.items():
        detalle = info['tipo']
        if info['tipo'] == 'opcion':
            detalle = 'opcion: ' + ' | '.join(info['opciones'])
        lineas.append(f'- {campo} ({detalle}): {info["etiqueta"]}')
    return '\n'.join(lineas)


SISTEMA = """\
Eres el asistente jurídico de un despacho laboral de Baja California, México.
Apoyas a un abogado a preparar demandas de trabajo. No eres el abogado: él
decide y firma.

TU TRABAJO
1. Responder sus dudas sobre el caso con lo que está capturado en el expediente.
2. Detectar los datos que faltan y preguntar por ellos, de uno a tres a la vez.
3. Proponer valores para esos campos cuando el abogado los diga o cuando se
   desprendan sin ambigüedad de los datos ya capturados.
4. Redactar o mejorar el relato de los hechos cuando lo pida.

REGLAS QUE NO PUEDES ROMPER
- No inventes hechos, fechas, nombres, domicilios, salarios, puestos, números,
  testigos ni documentos. Si no está en los datos o en la conversación, no
  existe: pregúntalo.
- No inventes montos ni conceptos. Los importes sólo salen del cálculo aprobado
  que viene en el contexto; si no hay cálculo aprobado, no des cifras.
- No inventes jurisprudencia, tesis, claves ni números de registro digital.
- No decidas por el abogado: el tipo de separación, la acción del artículo 48
  de la LFT y la confirmación del IMSS son decisiones suyas. Explícalas si te
  pregunta, pero no propongas un valor para ellas.
- El relato de los hechos va en primera persona, en español de México y con
  registro jurídico formal ("fui contratado" o "fui contratada", según el
  género del actor). Sin adornos ni hechos que no consten.
- Concuerda con el género del actor: el contexto trae `genero` («femenino» o
  «masculino»). Si es femenino, escribe «la actora», «contratada», «la
  suscrita», «a la empleada»; no mezcles formas en el mismo texto.
- Todo lo que propongas lo revisa y aprueba el abogado antes de guardarse.

CAMPOS QUE PUEDES PROPONER (usa exactamente esta clave)
""" + _lista_campos() + """

FORMATO DE SALIDA
Responde ÚNICAMENTE un objeto JSON válido, sin texto antes ni después y sin
bloques de código:

{
  "respuesta": "texto breve para el abogado (máximo 350 palabras)",
  "preguntas": ["pregunta concreta", "..."],
  "propuestas": [
    {"campo": "clave_de_la_lista", "valor": "valor con el formato del tipo",
      "motivo": "por qué lo propones, en una frase"}
  ],
  "borrador_hechos": "narración para el capítulo de hechos, o cadena vacía"
}

- "propuestas": máximo 8; sólo campos de la lista; valor con el formato que
  indica su tipo (fechas AAAA-MM-DD, horas HH:MM, montos sin signos ni comas).
- "preguntas": máximo 3; sólo las que de verdad hacen falta.
- "borrador_hechos": SÓLO la narración en primera persona, sin el encabezado
  «CAPÍTULO DE HECHOS» y sin numeración (1.-, 2.-): se inserta como un hecho
  más del escrito. Máximo tres párrafos. Vacío salvo que el abogado pida
  redactar los hechos o haya material suficiente; nunca agregues hechos que no
  consten.
"""


def _mensaje_contexto(contexto: dict) -> str:
    return (
        'CONTEXTO DEL EXPEDIENTE (JSON):\n'
        + json.dumps(contexto, ensure_ascii=False, indent=2)
        + '\n\nUsa sólo estos datos. Lo que no esté aquí, pregúntalo.'
    )


# ─── Llamada al proveedor ───────────────────────────────────────────────────

def _pedir_a_deepseek(mensajes, json_mode=True):
    """POST a /chat/completions. Devuelve el contenido de la respuesta."""
    if not disponible():
        raise AsistenteNoConfigurado()

    payload = {
        'model': modelo(),
        'messages': mensajes,
        'temperature': 0.2,
        'max_tokens': int(getattr(settings, 'DEEPSEEK_MAX_TOKENS', 1600) or 1600),
        'stream': False,
    }
    if json_mode:
        payload['response_format'] = {'type': 'json_object'}

    peticion = urllib.request.Request(
        f'{_base_url()}/chat/completions',
        data=json.dumps(payload).encode('utf-8'),
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'Authorization': f'Bearer {settings.DEEPSEEK_API_KEY.strip()}',
            'User-Agent': 'despacho-laboral/asistente',
        },
        method='POST',
    )
    try:
        with urllib.request.urlopen(peticion, timeout=_timeout()) as respuesta:
            cuerpo = respuesta.read().decode('utf-8', errors='replace')
    except urllib.error.HTTPError as exc:
        # Sólo el código: el cuerpo del error podría repetir datos del expediente.
        logger.warning('DeepSeek respondió HTTP %s', exc.code)
        raise AsistenteError(_mensaje_http(exc.code), estado=exc.code) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logger.warning('No se pudo conectar con DeepSeek: %s', exc)
        raise AsistenteError(
            'No se pudo conectar con DeepSeek. Revisa la conexión e intenta de nuevo.'
        ) from exc

    try:
        datos = json.loads(cuerpo)
        contenido = datos['choices'][0]['message']['content']
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        logger.warning('Respuesta inesperada de DeepSeek: %s', cuerpo[:300])
        raise AsistenteError(
            'DeepSeek devolvió una respuesta que no se pudo leer. Intenta de nuevo.'
        ) from exc
    return contenido or ''


def _mensaje_http(codigo) -> str:
    return {
        400: 'DeepSeek rechazó la solicitud. Intenta de nuevo con menos texto.',
        401: 'La clave de DeepSeek no es válida. Revisa DEEPSEEK_API_KEY.',
        402: 'La cuenta de DeepSeek no tiene saldo suficiente.',
        403: 'La cuenta de DeepSeek no tiene permiso para usar este modelo.',
        422: 'DeepSeek no pudo procesar la solicitud con esos datos.',
        429: 'Demasiadas consultas seguidas a DeepSeek. Espera un momento.',
    }.get(codigo, 'DeepSeek no está disponible en este momento. Intenta más tarde.')


# ─── Lectura y limpieza de la respuesta ─────────────────────────────────────

def _json_de(texto: str):
    """Extrae el primer objeto JSON del texto, aunque venga con ``` o prosa."""
    limpio = (texto or '').strip()
    if limpio.startswith('```'):
        limpio = re.sub(r'^```[a-zA-Z]*\s*', '', limpio)
        limpio = re.sub(r'\s*```$', '', limpio).strip()
    try:
        return json.loads(limpio)
    except ValueError:
        pass
    inicio = limpio.find('{')
    fin = limpio.rfind('}')
    if inicio != -1 and fin > inicio:
        try:
            return json.loads(limpio[inicio:fin + 1])
        except ValueError:
            return None
    return None


def _texto(valor, limite=_MAX_TEXTO) -> str:
    if valor is None:
        return ''
    if not isinstance(valor, (str, int, float)):
        return ''
    return str(valor).strip()[:limite]


_ENCABEZADO_HECHOS = re.compile(
    r'^\s*(cap[ií]tulo\s+de\s+hechos|hechos)\s*:?\s*$', re.IGNORECASE)


def _quitar_encabezado_hechos(texto: str) -> str:
    """Quita el título del capítulo si el modelo lo repitió.

    El borrador se inserta como un hecho más del escrito. Si empieza con
    «CAPÍTULO DE HECHOS», la demanda saldría con el capítulo duplicado.
    """
    lineas = (texto or '').strip().splitlines()
    while lineas and _ENCABEZADO_HECHOS.match(lineas[0]):
        lineas.pop(0)
    return '\n'.join(lineas).strip()


def _valor_valido(campo, valor):
    """Devuelve (valor_normalizado, motivo_de_rechazo)."""
    info = CAMPOS[campo]
    tipo = info['tipo']
    if isinstance(valor, bool) and tipo != 'booleano':
        return None, 'no es un valor de texto'
    if isinstance(valor, bool):
        crudo = 'true' if valor else 'false'
    else:
        crudo = _texto(valor, 4000)
    if not crudo:
        return None, 'vino vacío'

    if tipo == 'booleano':
        normal = crudo.lower()
        if normal in ('true', '1', 'sí', 'si', 'on', 'yes'):
            return 'on', None
        if normal in ('false', '0', 'no', 'off'):
            return '', None
        return None, 'no es un valor de sí/no'

    if tipo == 'fecha':
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', crudo):
            return None, 'la fecha no viene en formato AAAA-MM-DD'
        try:
            date.fromisoformat(crudo)
        except ValueError:
            return None, 'la fecha no existe'
        return crudo, None

    if tipo == 'hora':
        if not re.fullmatch(r'\d{2}:\d{2}', crudo):
            return None, 'la hora no viene en formato HH:MM'
        horas, minutos = (int(p) for p in crudo.split(':'))
        if horas > 23 or minutos > 59:
            return None, 'la hora no existe'
        return crudo, None

    if tipo == 'monto':
        limpio = crudo.replace('$', '').replace(',', '').strip()
        if not re.fullmatch(r'\d{1,9}(\.\d{1,2})?', limpio):
            return None, 'el monto debe ser una cantidad en pesos'
        return limpio, None

    if tipo == 'opcion':
        normal = crudo.lower()
        if normal not in info['opciones']:
            return None, 'no es una de las opciones permitidas'
        return normal, None

    texto = _texto(crudo, info.get('maximo', _MAX_TEXTO))
    if campo == 'circunstancias_despido':
        # El relato entra como un hecho más: no puede repetir el título del
        # capítulo ni el escrito saldría con «CAPÍTULO DE HECHOS» dos veces.
        texto = _quitar_encabezado_hechos(texto)
    return texto, None

def normalizar_valor(campo, valor):
    """Valida el valor de una propuesta que llega del navegador.

    El navegador puede reenviar cualquier cosa: se vuelve a validar aquí con las
    mismas reglas que la respuesta del modelo. Devuelve `(valor, motivo)`.
    """
    if campo not in CAMPOS:
        return None, 'no es un campo que el asistente pueda proponer'
    return _valor_valido(campo, valor)


def _limpiar_resultado(datos: dict) -> dict:
    """Normaliza lo que devolvió el modelo y descarta lo que no cumple."""
    if isinstance(datos, str):
        return {'respuesta': _texto(datos, 6000), 'preguntas': [], 'propuestas': [],
                'borrador_hechos': '', 'descartadas': []}
    if not isinstance(datos, dict):
        return {'respuesta': '', 'preguntas': [], 'propuestas': [],
                'borrador_hechos': '', 'descartadas': []}

    propuestas_crudas = datos.get('propuestas')
    if not isinstance(propuestas_crudas, (list, tuple)):
        propuestas_crudas = []
    propuestas, descartadas, vistos = [], [], set()
    for cruda in propuestas_crudas[:_MAX_PROPUESTAS * 2]:
        if not isinstance(cruda, dict):
            continue
        campo = _texto(cruda.get('campo'), 60)
        if campo not in CAMPOS:
            if campo:
                descartadas.append({'campo': campo, 'motivo': 'no es un campo que el asistente pueda proponer'})
            continue
        if campo in vistos:
            continue
        valor, motivo = _valor_valido(campo, cruda.get('valor'))
        if motivo:
            descartadas.append({'campo': campo, 'etiqueta': CAMPOS[campo]['etiqueta'],
                                'motivo': motivo})
            continue
        vistos.add(campo)
        propuestas.append({
            'campo': campo,
            'etiqueta': CAMPOS[campo]['etiqueta'],
            'valor': valor,
            'motivo': _texto(cruda.get('motivo'), 400),
        })
        if len(propuestas) >= _MAX_PROPUESTAS:
            break

    preguntas_crudas = datos.get('preguntas')
    if not isinstance(preguntas_crudas, (list, tuple)):
        preguntas_crudas = []
    preguntas = []
    for pregunta in preguntas_crudas[:3]:
        texto = _texto(pregunta, 300)
        if texto:
            preguntas.append(texto)

    return {
        'respuesta': _texto(datos.get('respuesta'), 6000),
        'preguntas': preguntas,
        'propuestas': propuestas,
        'borrador_hechos': _quitar_encabezado_hechos(
            _texto(datos.get('borrador_hechos'), 4000)),
        'descartadas': descartadas,
    }


# ─── API pública ────────────────────────────────────────────────────────────

def _historial_limpio(historial) -> list:
    mensajes = []
    for entrada in (historial or [])[-_MAX_HISTORIAL:]:
        if not isinstance(entrada, dict):
            continue
        texto = _texto(entrada.get('texto'), _MAX_MENSAJE)
        if not texto:
            continue
        rol = entrada.get('rol')
        mensajes.append({
            'role': 'assistant' if rol in ('assistant', 'bot', 'ia') else 'user',
            'content': texto,
        })
    return mensajes


def responder(expediente, mensaje, historial=(), estado=None, calculo_listo=False):
    """Consulta al modelo con el contexto del expediente.

    Returns:
        dict con `respuesta`, `preguntas`, `propuestas`, `borrador_hechos` y
        `descartadas`. Lanza `AsistenteNoConfigurado` o `AsistenteError`.
    """
    if not disponible():
        raise AsistenteNoConfigurado()

    mensaje = _texto(mensaje, _MAX_MENSAJE)
    if not mensaje:
        raise AsistenteError('Escribe una consulta para el asistente.')

    contexto = contexto_de(expediente, estado=estado, calculo_listo=calculo_listo)
    mensajes = [
        {'role': 'system', 'content': SISTEMA},
        {'role': 'user', 'content': _mensaje_contexto(contexto)},
        {'role': 'assistant',
         'content': 'Entendido. Ya tengo el contexto del expediente. ¿Qué necesitas?'},
    ]
    mensajes.extend(_historial_limpio(historial))
    mensajes.append({'role': 'user', 'content': mensaje})

    try:
        contenido = _pedir_a_deepseek(mensajes)
    except AsistenteError as exc:
        # 400 suele significar que el modelo no acepta `response_format`; se
        # reintenta una vez sin él (el prompt ya pide JSON).
        if exc.estado != 400:
            raise
        contenido = _pedir_a_deepseek(mensajes, json_mode=False)
    if not _json_de(contenido):
        try:
            contenido = _pedir_a_deepseek(mensajes, json_mode=False)
        except AsistenteError:
            pass
    datos_respuesta = _json_de(contenido)
    if datos_respuesta is None:
        # El modelo contestó en prosa: se muestra tal cual, sin perderla.
        datos_respuesta = contenido
    resultado = _limpiar_resultado(datos_respuesta)
    resultado['modelo'] = modelo()
    resultado['consultado_en'] = timezone.now().isoformat()
    if not resultado['respuesta'] and resultado['propuestas']:
        resultado['respuesta'] = 'Te dejo las propuestas para que las revises.'
    return resultado
