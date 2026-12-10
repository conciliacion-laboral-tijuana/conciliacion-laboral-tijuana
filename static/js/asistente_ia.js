/* Asistente de demandas (DeepSeek): conversación y aplicación de propuestas.

   Nada de lo que responde el modelo se guarda solo. Cada propuesta se pinta en
   una tarjeta con su botón «Aplicar»; al aplicarla se manda al endpoint, que
   vuelve a validar el valor y guarda por la misma ruta que la captura manual.
   Después de aplicar se recarga la página para refrescar el semáforo y el
   documento. */
(function () {
  'use strict';

  const caja = document.getElementById('asistente');
  if (!caja) return;

  const hilo = document.getElementById('asistente-hilo');
  const entrada = document.getElementById('asistente-entrada');
  const boton = document.getElementById('asistente-enviar');
  const csrfInput = document.getElementById('asistente-csrf');
  const disponible = caja.dataset.disponible === '1';
  const urlMensaje = caja.dataset.mensajeUrl;
  const urlAplicar = caja.dataset.aplicarUrl;
  const historial = [];
  let ocupado = false;

  if (!hilo || !entrada || !boton) return;

  function csrf() {
    return csrfInput ? csrfInput.value : '';
  }

  function alFinal() {
    hilo.scrollTop = hilo.scrollHeight;
  }

  function burbuja(texto, clases) {
    const div = document.createElement('div');
    div.className = 'asistente-mensaje ' + clases;
    const p = document.createElement('p');
    p.textContent = texto;
    div.appendChild(p);
    hilo.appendChild(div);
    alFinal();
    return div;
  }

  function nota(texto) {
    const div = document.createElement('p');
    div.className = 'asistente-motivo';
    div.textContent = texto;
    hilo.appendChild(div);
    alFinal();
  }

  function bloquear(estado) {
    entrada.disabled = estado || !disponible;
    boton.disabled = estado || !disponible;
    boton.classList.toggle('btn-deshabilitado', estado || !disponible);
  }

  // ─── Propuestas ──────────────────────────────────────────────────────────
  function tarjetaPropuesta(propuesta) {
    const tarjeta = document.createElement('div');
    tarjeta.className = 'asistente-tarjeta';

    const titulo = document.createElement('h4');
    titulo.textContent = propuesta.etiqueta || propuesta.campo;

    const valor = document.createElement('div');
    valor.className = 'asistente-valor';
    valor.textContent = (propuesta.valor === '' || propuesta.valor === null)
      ? '(dejar el campo vacío)' : String(propuesta.valor);

    const motivo = document.createElement('p');
    motivo.className = 'asistente-motivo';
    motivo.textContent = propuesta.motivo ? 'Por qué: ' + propuesta.motivo : '';

    const acciones = document.createElement('div');
    acciones.className = 'asistente-acciones';

    const aplicar = document.createElement('button');
    aplicar.type = 'button';
    aplicar.className = 'btn-link btn-azul';
    aplicar.textContent = 'Aplicar';
    aplicar.addEventListener('click', function () {
      aplicarPropuestas([{ campo: propuesta.campo, valor: propuesta.valor }]);
    });

    const descartar = document.createElement('button');
    descartar.type = 'button';
    descartar.className = 'btn-link btn-borde';
    descartar.textContent = 'Descartar';
    descartar.addEventListener('click', function () { tarjeta.remove(); });

    acciones.appendChild(aplicar);
    acciones.appendChild(descartar);
    tarjeta.appendChild(titulo);
    tarjeta.appendChild(valor);
    if (propuesta.motivo) tarjeta.appendChild(motivo);
    tarjeta.appendChild(acciones);
    return tarjeta;
  }

  async function aplicarPropuestas(lista) {
    if (!lista || !lista.length) return;
    let respuesta;
    try {
      respuesta = await fetch(urlAplicar, {
        method: 'POST',
        credentials: 'same-origin',
        headers: {
          'Content-Type': 'application/json',
          'X-CSRFToken': csrf()
        },
        body: JSON.stringify({ propuestas: lista })
      });
    } catch (error) {
      burbuja('No se pudo conectar con el servidor para guardar la propuesta.', 'error');
      return;
    }

    let datos = {};
    try { datos = await respuesta.json(); } catch (error) { datos = {}; }

    if (!respuesta.ok) {
      burbuja(datos.error || 'No se pudieron aplicar las propuestas.', 'error');
      return;
    }

    const problemas = [];
    Object.keys(datos.errores || {}).forEach(function (campo) {
      problemas.push(campo + ': ' + (datos.errores[campo] || []).join(' '));
    });
    (datos.descartadas || []).forEach(function (d) {
      problemas.push((d.etiqueta || d.campo) + ': ' + d.motivo);
    });
    if (problemas.length) {
      burbuja('Algunas propuestas no se aplicaron:\n' + problemas.join('\n'), 'error');
    }

    if ((datos.aplicadas || []).length) {
      burbuja('Guardado: ' + datos.aplicadas.join(', ') + '. Actualizando la pantalla…', 'bot');
      window.setTimeout(function () { window.location.reload(); }, 700);
    }
  }

  // ─── Respuesta del modelo ────────────────────────────────────────────────
  function pintarRespuesta(datos) {
    const mensaje = burbuja(datos.respuesta || 'Listo.', 'bot');

    if (Array.isArray(datos.preguntas) && datos.preguntas.length) {
      const lista = document.createElement('ul');
      datos.preguntas.forEach(function (pregunta) {
        const item = document.createElement('li');
        item.textContent = pregunta;
        lista.appendChild(item);
      });
      mensaje.appendChild(lista);
    }

    if (datos.borrador_hechos) {
      const tarjeta = document.createElement('div');
      tarjeta.className = 'asistente-tarjeta';

      const titulo = document.createElement('h4');
      titulo.textContent = 'Borrador del capítulo de hechos';

      const texto = document.createElement('div');
      texto.className = 'asistente-borrador';
      texto.textContent = datos.borrador_hechos;

      const acciones = document.createElement('div');
      acciones.className = 'asistente-acciones';
      const usar = document.createElement('button');
      usar.type = 'button';
      usar.className = 'btn-link btn-azul';
      usar.textContent = 'Usar como circunstancias del despido';
      usar.addEventListener('click', function () {
        aplicarPropuestas([{ campo: 'circunstancias_despido', valor: datos.borrador_hechos }]);
      });
      const descartar = document.createElement('button');
      descartar.type = 'button';
      descartar.className = 'btn-link btn-borde';
      descartar.textContent = 'Descartar';
      descartar.addEventListener('click', function () { tarjeta.remove(); });

      acciones.appendChild(usar);
      acciones.appendChild(descartar);
      tarjeta.appendChild(titulo);
      tarjeta.appendChild(texto);
      tarjeta.appendChild(acciones);
      hilo.appendChild(tarjeta);
    }

    if (Array.isArray(datos.propuestas) && datos.propuestas.length) {
      const bloque = document.createElement('div');
      bloque.className = 'asistente-tarjeta';
      const titulo = document.createElement('h4');
      titulo.textContent = 'Datos que propone el asistente';
      bloque.appendChild(titulo);
      datos.propuestas.forEach(function (propuesta) {
        bloque.appendChild(tarjetaPropuesta(propuesta));
      });
      if (datos.propuestas.length > 1) {
        const acciones = document.createElement('div');
        acciones.className = 'asistente-acciones';
        const todas = document.createElement('button');
        todas.type = 'button';
        todas.className = 'btn-link btn-azul';
        todas.textContent = 'Aplicar todas';
        todas.addEventListener('click', function () {
          aplicarPropuestas(datos.propuestas.map(function (p) {
            return { campo: p.campo, valor: p.valor };
          }));
        });
        acciones.appendChild(todas);
        bloque.appendChild(acciones);
      }
      hilo.appendChild(bloque);
    }

    if (Array.isArray(datos.descartadas) && datos.descartadas.length) {
      nota('Se descartaron ' + datos.descartadas.length +
        ' propuesta(s) por no cumplir el formato o no ser campos permitidos.');
    }
    alFinal();
  }

  // ─── Consulta ────────────────────────────────────────────────────────────
  async function consultar(textoCrudo) {
    if (!disponible || ocupado) return;
    const texto = (textoCrudo || '').trim();
    if (!texto) return;

    ocupado = true;
    bloquear(true);
    burbuja(texto, 'user');
    const esperando = burbuja('Pensando…', 'bot esperando');

    try {
      const respuesta = await fetch(urlMensaje, {
        method: 'POST',
        credentials: 'same-origin',
        headers: {
          'Content-Type': 'application/json',
          'X-CSRFToken': csrf()
        },
        body: JSON.stringify({ mensaje: texto, historial: historial })
      });
      let datos = {};
      try { datos = await respuesta.json(); } catch (error) { datos = {}; }
      esperando.remove();

      if (!respuesta.ok) {
        burbuja(datos.error || 'El asistente no respondió. Intenta de nuevo.', 'error');
        return;
      }
      pintarRespuesta(datos);
      historial.push({ rol: 'user', texto: texto });
      historial.push({ rol: 'assistant', texto: datos.respuesta || '' });
      if (historial.length > 12) historial.splice(0, historial.length - 12);
    } catch (error) {
      esperando.remove();
      burbuja('No se pudo conectar con el servidor. Revisa tu conexión.', 'error');
    } finally {
      ocupado = false;
      bloquear(false);
      entrada.focus();
    }
  }

  // ─── Eventos ─────────────────────────────────────────────────────────────
  boton.addEventListener('click', function () {
    const texto = entrada.value;
    if (!texto.trim()) return;
    entrada.value = '';
    consultar(texto);
  });

  entrada.addEventListener('keydown', function (evento) {
    if (evento.key === 'Enter' && !evento.shiftKey) {
      evento.preventDefault();
      const texto = entrada.value;
      if (!texto.trim()) return;
      entrada.value = '';
      consultar(texto);
    }
  });

  document.querySelectorAll('.asistente-atajo').forEach(function (atajo) {
    atajo.addEventListener('click', function () {
      consultar(atajo.dataset.prompt || atajo.textContent);
    });
  });

  bloquear(false);
  entrada.focus();
})();
