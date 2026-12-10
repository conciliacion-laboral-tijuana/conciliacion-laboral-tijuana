"""Pruebas del asistente de demandas con DeepSeek.

Lo que se fija aquí es el contrato de seguridad del asistente, no la calidad de
las respuestas del modelo (eso no se puede probar sin llamar al proveedor):

  * sin clave no se llama a nadie y la pantalla lo dice;
  * sólo se aceptan los campos de `asistente_ia.CAMPOS` (nunca `tipo_despido`,
    `imss_confirmado` ni un campo arbitrario que invente el modelo);
  * fechas, horas, montos y booleanos se validan antes de ofrecerlos y otra vez
    antes de guardarlos;
  * aplicar una propuesta usa la misma validación que la captura manual;
  * el contexto que se manda al modelo no incluye teléfono, correo ni documentos.
"""

import json
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings

from . import asistente_ia
from .models import Cliente, Expediente


def _cliente(**extra):
    datos = dict(
        nombre='JUAN PÉREZ LÓPEZ', curp='PELJ890312HBCRRN08',
        nacionalidad='mexicana', ciudad='Tijuana',
        puesto='Operador de montacargas', salario=Decimal('12400.00'),
        fecha_ingreso=date(2019, 3, 4), fecha_salida=date(2026, 1, 28),
        telefono='6641234567', email='juan@example.com',
        empresa='Transportes del Pacífico',
        empresa_razon_social='Transportes del Pacífico, S.A. de C.V.',
    )
    datos.update(extra)
    return Cliente.objects.create(**datos)


class BaseAsistenteTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user('abogada_ia')
        cls.user.profile.rol = 'abogada'
        cls.user.profile.puede_generar_documentos = True
        cls.user.profile.save()

    def setUp(self):
        from django.core.cache import cache
        cache.clear()  # el tope de consultas vive en la caché entre pruebas
        self.expediente = Expediente.objects.create(
            cliente=_cliente(), asesor=self.user, tipo_despido='injustificado')
        self.client.force_login(self.user)

    def _mensaje(self, texto='¿Qué me falta?'):
        return self.client.post(
            f'/expedientes/{self.expediente.pk}/demanda/asistente-ia/mensaje/',
            data=json.dumps({'mensaje': texto}),
            content_type='application/json')

    def _aplicar(self, propuestas):
        return self.client.post(
            f'/expedientes/{self.expediente.pk}/demanda/asistente-ia/aplicar/',
            data=json.dumps({'propuestas': propuestas}),
            content_type='application/json')


# ─── Configuración y campos ─────────────────────────────────────────────────

class ConfiguracionTest(TestCase):
    @override_settings(DEEPSEEK_API_KEY='')
    def test_sin_clave_no_esta_disponible(self):
        self.assertFalse(asistente_ia.disponible())

    @override_settings(DEEPSEEK_API_KEY='sk-de-prueba')
    def test_con_clave_esta_disponible(self):
        self.assertTrue(asistente_ia.disponible())

    @override_settings(DEEPSEEK_API_KEY='tu_clave_aqui')
    def test_el_marcador_de_ejemplo_no_cuenta_como_clave(self):
        self.assertFalse(asistente_ia.disponible())

    @override_settings(DEEPSEEK_API_KEY='')
    def test_responder_sin_clave_no_llama_al_proveedor(self):
        user = User.objects.create_user('sin_clave')
        expediente = Expediente.objects.create(cliente=_cliente(), asesor=user)
        with patch('expedientes.asistente_ia._pedir_a_deepseek') as llamada:
            with self.assertRaises(asistente_ia.AsistenteNoConfigurado):
                asistente_ia.responder(expediente, 'Hola')
            llamada.assert_not_called()


class CamposTest(TestCase):
    def test_todos_los_campos_existen_en_el_modelo(self):
        for campo in asistente_ia.CAMPOS:
            with self.subTest(campo=campo):
                Cliente._meta.get_field(campo)  # no lanza FieldDoesNotExist

    def test_los_campos_aplicables_estan_en_el_formulario(self):
        from .forms import ClienteForm
        del_formulario = set(ClienteForm().fields)
        for campo in asistente_ia.CAMPOS_APLICABLES:
            if campo == 'descripcion_hechos':  # se guarda aparte, no está en el acordeón
                continue
            with self.subTest(campo=campo):
                self.assertIn(campo, del_formulario)

    def test_las_decisiones_juridicas_no_se_pueden_proponer(self):
        for decision in ('tipo_despido', 'imss_confirmado', 'accion_preferida'):
            with self.subTest(decision=decision):
                self.assertNotIn(decision, asistente_ia.CAMPOS)

    def test_el_prompt_lista_todos_los_campos(self):
        for campo in asistente_ia.CAMPOS:
            with self.subTest(campo=campo):
                self.assertIn(campo, asistente_ia.SISTEMA)


class ValoresTest(TestCase):
    def test_fecha_valida(self):
        self.assertEqual(asistente_ia.normalizar_valor('fecha_ingreso', '2019-03-04'),
                         ('2019-03-04', None))

    def test_fecha_invalida_se_rechaza(self):
        for crudo in ('04/03/2019', '2019-13-40', 'ayer'):
            with self.subTest(crudo=crudo):
                valor, motivo = asistente_ia.normalizar_valor('fecha_ingreso', crudo)
                self.assertIsNone(valor)
                self.assertTrue(motivo)

    def test_hora_valida_y_limites(self):
        self.assertEqual(asistente_ia.normalizar_valor('horario_entrada', '08:00'),
                         ('08:00', None))
        self.assertIsNotNone(asistente_ia.normalizar_valor('horario_entrada', '25:00')[1])

    def test_monto_quita_simbolos_y_comas(self):
        self.assertEqual(asistente_ia.normalizar_valor('salario', '$12,400.00'),
                         ('12400.00', None))
        self.assertIsNone(asistente_ia.normalizar_valor('salario', 'doce mil')[0])

    def test_booleano_se_normaliza(self):
        self.assertEqual(asistente_ia.normalizar_valor('hubo_documento_despido', True),
                         ('on', None))
        self.assertEqual(asistente_ia.normalizar_valor('hubo_documento_despido', False),
                         ('', None))
        self.assertIsNone(asistente_ia.normalizar_valor('hubo_documento_despido', 'quizá')[0])

    def test_opcion_fuera_de_lista_se_rechaza(self):
        self.assertEqual(asistente_ia.normalizar_valor('modalidad_despido', 'Verbal'),
                         ('verbal', None))
        self.assertIsNone(asistente_ia.normalizar_valor('modalidad_despido', 'otra')[0])

    def test_campo_desconocido_se_rechaza(self):
        valor, motivo = asistente_ia.normalizar_valor('oficina', 'Tijuana')
        self.assertIsNone(valor)
        self.assertTrue(motivo)

    def test_booleano_no_sirve_como_texto(self):
        valor, motivo = asistente_ia.normalizar_valor('puesto', True)
        self.assertIsNone(valor)
        self.assertTrue(motivo)

    def test_las_circunstancias_no_repiten_el_encabezado_del_capitulo(self):
        valor, motivo = asistente_ia.normalizar_valor(
            'circunstancias_despido',
            'CAPÍTULO DE HECHOS\n\nEl viernes me dijeron que no volviera.')
        self.assertIsNone(motivo)
        self.assertEqual(valor, 'El viernes me dijeron que no volviera.')


# ─── Lectura de la respuesta del modelo ─────────────────────────────────────

class LimpiezaRespuestaTest(TestCase):
    def test_lee_json_limpio(self):
        datos = asistente_ia._json_de('{"respuesta": "ok", "propuestas": []}')
        self.assertEqual(datos['respuesta'], 'ok')

    def test_lee_json_entre_prosa_y_bloques(self):
        datos = asistente_ia._json_de(
            'Claro, aquí va:\n```json\n{"respuesta": "ok"}\n```\nEspero que sirva.')
        self.assertEqual(datos['respuesta'], 'ok')

    def test_descarta_campos_no_permitidos(self):
        limpio = asistente_ia._limpiar_resultado({
            'respuesta': 'ok',
            'propuestas': [
                {'campo': 'tipo_despido', 'valor': 'rescision'},
                {'campo': 'oficina', 'valor': 'Tijuana'},
                {'campo': 'puesto', 'valor': 'Operador'},
            ],
        })
        self.assertEqual([p['campo'] for p in limpio['propuestas']], ['puesto'])
        self.assertEqual(len(limpio['descartadas']), 2)

    def test_no_duplica_campo(self):
        limpio = asistente_ia._limpiar_resultado({
            'propuestas': [
                {'campo': 'puesto', 'valor': 'Operador'},
                {'campo': 'puesto', 'valor': 'Chofer'},
            ],
        })
        self.assertEqual(len(limpio['propuestas']), 1)
        self.assertEqual(limpio['propuestas'][0]['valor'], 'Operador')

    def test_tope_de_propuestas(self):
        claves = [campo for campo, info in asistente_ia.CAMPOS.items()
                  if info['tipo'] == 'texto'][:20]
        self.assertGreater(len(claves), asistente_ia._MAX_PROPUESTAS)
        limpio = asistente_ia._limpiar_resultado({
            'propuestas': [
                {'campo': campo, 'valor': f'texto para {campo}'} for campo in claves
            ],
        })
        self.assertEqual(len(limpio['propuestas']), asistente_ia._MAX_PROPUESTAS)

    def test_tope_de_preguntas(self):
        limpio = asistente_ia._limpiar_resultado({
            'preguntas': ['a', 'b', 'c', 'd', 'e'],
        })
        self.assertEqual(len(limpio['preguntas']), 3)

    def test_texto_que_no_es_json_se_usa_como_respuesta(self):
        limpio = asistente_ia._limpiar_resultado(
            asistente_ia._json_de('No pude entender la consulta.') or {})
        self.assertEqual(limpio['propuestas'], [])

    def test_un_json_de_texto_plano_se_usa_como_respuesta(self):
        limpio = asistente_ia._limpiar_resultado(
            asistente_ia._json_de('"No pude entender la consulta."'))
        self.assertEqual(limpio['respuesta'], 'No pude entender la consulta.')

    def test_el_borrador_no_repite_el_encabezado_del_capitulo(self):
        limpio = asistente_ia._limpiar_resultado({
            'borrador_hechos': 'CAPÍTULO DE HECHOS:\n\n1.- Fui contratada.',
        })
        self.assertFalse(limpio['borrador_hechos'].lower().startswith('capítulo'))
        self.assertIn('Fui contratada', limpio['borrador_hechos'])


# ─── Contexto que sale del despacho ─────────────────────────────────────────

class ContextoTest(BaseAsistenteTest):
    def test_no_manda_telefono_ni_correo(self):
        contexto = asistente_ia.contexto_de(self.expediente)
        serializado = json.dumps(contexto, ensure_ascii=False)
        self.assertNotIn('6641234567', serializado)
        self.assertNotIn('juan@example.com', serializado)
        self.assertIn('JUAN PÉREZ LÓPEZ', serializado)

    def test_incluye_los_faltantes_y_el_documento(self):
        contexto = asistente_ia.contexto_de(self.expediente)
        self.assertTrue(contexto['faltantes'])
        self.assertIn('documento_actual', contexto)
        self.assertFalse(contexto['calculo_aprobado'])

    def test_incluye_el_relato_del_asesor(self):
        self.expediente.cliente.descripcion_hechos = 'Lo corrieron el lunes.'
        self.expediente.cliente.save(update_fields=['descripcion_hechos'])
        contexto = asistente_ia.contexto_de(self.expediente)
        self.assertEqual(contexto['datos_capturados']['descripcion_hechos'],
                         'Lo corrieron el lunes.')

    def test_incluye_el_genero_del_actor(self):
        self.expediente.cliente.genero = 'femenino'
        self.expediente.cliente.save(update_fields=['genero'])
        contexto = asistente_ia.contexto_de(self.expediente)
        self.assertEqual(contexto['datos_capturados']['genero'], 'femenino')

    def test_el_documento_no_se_corta_antes_de_los_hechos(self):
        contexto = asistente_ia.contexto_de(self.expediente)
        self.assertIn('HECHOS', contexto['documento_actual'])
        self.assertNotIn('texto recortado', contexto['documento_actual'])

    def test_si_el_documento_es_enorme_avisa_que_se_recorto(self):
        with patch('expedientes.redaccion.generar_texto_completo',
                   return_value='x' * (asistente_ia._MAX_DOCUMENTO + 100)):
            contexto = asistente_ia.contexto_de(self.expediente)
        self.assertIn('texto recortado', contexto['documento_actual'])
        self.assertLessEqual(len(contexto['documento_actual']),
                             asistente_ia._MAX_DOCUMENTO + 100)


# ─── Endpoint de consulta ───────────────────────────────────────────────────

@override_settings(DEEPSEEK_API_KEY='sk-de-prueba', DEEPSEEK_MAX_CONSULTAS_HORA=40)
class MensajeViewTest(BaseAsistenteTest):
    def test_requiere_sesion(self):
        self.client.logout()
        respuesta = self._mensaje()
        self.assertEqual(respuesta.status_code, 302)

    def test_requiere_permiso_de_documentos(self):
        self.user.profile.puede_generar_documentos = False
        self.user.profile.rol = 'asesor'
        self.user.profile.save()
        self.assertEqual(self._mensaje().status_code, 403)

    @override_settings(DEEPSEEK_API_KEY='')
    def test_sin_clave_devuelve_503(self):
        respuesta = self._mensaje()
        self.assertEqual(respuesta.status_code, 503)
        self.assertIn('no está configurado', respuesta.json()['error'].lower())

    def test_mensaje_vacio_devuelve_400(self):
        self.assertEqual(self._mensaje('   ').status_code, 400)

    def test_devuelve_la_respuesta_del_modelo(self):
        contenido = json.dumps({
            'respuesta': 'Falta la CURP y el domicilio del patrón.',
            'preguntas': ['¿Cuál es la CURP?'],
            'propuestas': [
                {'campo': 'puesto', 'valor': 'Operador de montacargas',
                 'motivo': 'Ya está en los datos.'},
            ],
            'borrador_hechos': '',
        })
        with patch('expedientes.asistente_ia._pedir_a_deepseek',
                   return_value=contenido):
            respuesta = self._mensaje()

        self.assertEqual(respuesta.status_code, 200)
        datos = respuesta.json()
        self.assertIn('CURP', datos['respuesta'])
        self.assertEqual(datos['propuestas'][0]['campo'], 'puesto')
        self.assertEqual(datos['propuestas'][0]['etiqueta'], 'Puesto desempeñado')
        self.assertEqual(datos['preguntas'], ['¿Cuál es la CURP?'])

    def test_respuesta_en_prosa_se_muestra_tal_cual(self):
        with patch('expedientes.asistente_ia._pedir_a_deepseek',
                   return_value='No pude entender la consulta.'):
            respuesta = self._mensaje()
        self.assertEqual(respuesta.status_code, 200)
        self.assertIn('No pude entender', respuesta.json()['respuesta'])

    def test_error_del_proveedor_devuelve_502(self):
        with patch('expedientes.asistente_ia._pedir_a_deepseek',
                   side_effect=asistente_ia.AsistenteError('Sin saldo.', estado=402)):
            respuesta = self._mensaje()
        self.assertEqual(respuesta.status_code, 502)
        self.assertEqual(respuesta.json()['error'], 'Sin saldo.')

    def test_reintenta_sin_response_format_si_el_modelo_lo_rechaza(self):
        with patch('expedientes.asistente_ia._pedir_a_deepseek',
                   side_effect=[
                       asistente_ia.AsistenteError('response_format', estado=400),
                       '{"respuesta": "ok", "propuestas": []}',
                   ]) as llamada:
            respuesta = self._mensaje()
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(llamada.call_count, 2)
        self.assertFalse(llamada.call_args.kwargs.get('json_mode', True))

    @override_settings(DEEPSEEK_MAX_CONSULTAS_HORA=1)
    def test_limite_por_hora(self):
        with patch('expedientes.asistente_ia._pedir_a_deepseek',
                   return_value='{"respuesta": "ok"}'):
            self.assertEqual(self._mensaje().status_code, 200)
            self.assertEqual(self._mensaje().status_code, 429)


# ─── Endpoint de aplicar propuestas ─────────────────────────────────────────

class AplicarViewTest(BaseAsistenteTest):
    def test_aplica_campos_validos(self):
        respuesta = self._aplicar([
            {'campo': 'puesto', 'valor': 'Chofer de tráiler'},
            {'campo': 'salario', 'valor': '15000'},
            {'campo': 'fecha_ingreso', 'valor': '2020-05-01'},
        ])
        self.assertEqual(respuesta.status_code, 200)
        datos = respuesta.json()
        self.assertEqual(set(datos['aplicadas']),
                         {'puesto', 'salario', 'fecha_ingreso'})

        cliente = Cliente.objects.get(pk=self.expediente.cliente_id)
        self.assertEqual(cliente.puesto, 'Chofer de tráiler')
        self.assertEqual(cliente.salario, Decimal('15000'))
        self.assertEqual(cliente.fecha_ingreso, date(2020, 5, 1))

    def test_no_aplica_decisiones_ni_campos_inventados(self):
        respuesta = self._aplicar([
            {'campo': 'tipo_despido', 'valor': 'rescision'},
            {'campo': 'oficina', 'valor': 'Tijuana'},
        ])
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.json()['aplicadas'], [])
        self.assertEqual(len(respuesta.json()['descartadas']), 2)
        self.assertEqual(Expediente.objects.get(pk=self.expediente.pk).tipo_despido,
                         'injustificado')

    def test_fecha_invalida_no_se_guarda(self):
        respuesta = self._aplicar([{'campo': 'fecha_salida', 'valor': 'ayer'}])
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.json()['aplicadas'], [])
        self.assertEqual(self.expediente.cliente.fecha_salida, date(2026, 1, 28))

    def test_rechaza_salida_anterior_al_ingreso(self):
        respuesta = self._aplicar([{'campo': 'fecha_salida', 'valor': '2010-01-01'}])
        self.assertEqual(respuesta.status_code, 200)
        self.assertIn('fecha_salida', respuesta.json()['errores'])
        self.assertEqual(self.expediente.cliente.fecha_salida, date(2026, 1, 28))

    def test_guarda_el_relato_del_asesor(self):
        respuesta = self._aplicar([
            {'campo': 'descripcion_hechos', 'valor': 'Me despidieron sin aviso.'},
        ])
        self.assertEqual(respuesta.status_code, 200)
        self.assertIn('descripcion_hechos', respuesta.json()['aplicadas'])
        self.assertEqual(
            Cliente.objects.get(pk=self.expediente.cliente_id).descripcion_hechos,
            'Me despidieron sin aviso.')

    def test_guarda_las_circunstancias_que_entran_al_escrito(self):
        respuesta = self._aplicar([
            {'campo': 'circunstancias_despido', 'valor': 'Me citaron en la oficina.'},
        ])
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(
            Cliente.objects.get(pk=self.expediente.cliente_id).circunstancias_despido,
            'Me citaron en la oficina.')

    def test_sin_propuestas_devuelve_400(self):
        self.assertEqual(self._aplicar([]).status_code, 400)

    def test_requiere_permiso(self):
        self.user.profile.puede_generar_documentos = False
        self.user.profile.rol = 'asesor'
        self.user.profile.save()
        self.assertEqual(self._aplicar([{'campo': 'puesto', 'valor': 'X'}]).status_code,
                         403)


# ─── Pantalla ───────────────────────────────────────────────────────────────

class PantallaTest(BaseAsistenteTest):
    def test_la_pestana_y_el_panel_existen(self):
        respuesta = self.client.get(
            f'/expedientes/{self.expediente.pk}/demanda/asistente/?espacio=asistente')
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, 'Asistente de demandas')
        self.assertContains(respuesta, 'Asistente IA')

    def test_sin_clave_la_pantalla_lo_dice(self):
        with override_settings(DEEPSEEK_API_KEY=''):
            respuesta = self.client.get(
                f'/expedientes/{self.expediente.pk}/demanda/asistente/?espacio=asistente')
        self.assertContains(respuesta, 'no está configurado')

    @override_settings(DEEPSEEK_API_KEY='sk-de-prueba', DEEPSEEK_MODEL='deepseek-chat')
    def test_con_clave_la_pantalla_muestra_el_modelo(self):
        respuesta = self.client.get(
            f'/expedientes/{self.expediente.pk}/demanda/asistente/?espacio=asistente')
        self.assertContains(respuesta, 'deepseek-chat')
        self.assertNotContains(respuesta, 'no está configurado')
        self.assertContains(respuesta, 'asistente_ia.js')

    def test_el_espacio_no_renderiza_el_formulario_de_captura(self):
        respuesta = self.client.get(
            f'/expedientes/{self.expediente.pk}/demanda/asistente/?espacio=asistente')
        self.assertNotContains(respuesta, 'id="demandaForm"')

    def test_los_espacios_siguen_siendo_cinco(self):
        respuesta = self.client.get(
            f'/expedientes/{self.expediente.pk}/demanda/asistente/?espacio=datos')
        for titulo in ('Datos del caso', 'Estrategia y prestaciones',
                       'Jurisprudencia', 'Documento', 'Asistente IA'):
            with self.subTest(titulo=titulo):
                self.assertContains(respuesta, titulo)
