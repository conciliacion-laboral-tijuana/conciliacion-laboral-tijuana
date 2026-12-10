import json
import logging
import re
import threading
from decimal import Decimal
from datetime import datetime, timedelta
from pathlib import Path

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.forms import CheckboxInput

logger = logging.getLogger(__name__)

from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.contrib.auth.models import User
from django.contrib import messages
from django.core.cache import cache
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import Q, Count, Sum
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.views.generic import (
    CreateView, DetailView, ListView, TemplateView, UpdateView, View
)

from .forms import (ClienteForm, ClienteCapturaForm, DocumentoForm, ExpedienteForm, NotaForm,
                       SolicitudConciliacionForm, WhatsAppMessageForm,
                       CalculoLaboralForm, SimulacionForm, MachoteForm,
                       formularios_representacion, apoderados_de_referencia,
                       DemandadoAdicionalFormSet, JurisprudenciaForm)
from .models import (Cliente, Documento, Expediente, Movimiento, Nota,
                      SolicitudConciliacion, WhatsAppMessage, TareaConciliacion,
                      CalculoLaboral, LegalConfig, Aviso,
                      SolicitudTransferencia, Notificacion, Empresa,
                      ApoderadoLegal, AutorizadoNotificacion, DemandadoAdicional,
                      Jurisprudencia, TesisEnDemanda)
from .signals import registrar_movimiento



from .whatsapp import (enviar_whatsapp, generar_deep_link, renderizar_plantilla,
                        MENSAJES_TEMPLATE)
from .laboral_calculator import (calcular_desde_expediente, recalcular_calculo,
                                 _aplicar_conceptos_excluidos, datos_extra_de,
                                 advertencias_accion as advertencias_accion_cliente)
from .demanda_generator import generar_demanda_word, generar_demanda_html, html_a_docx, calculo_para_demanda
from .models import Machote
from .marcadores import get_marcadores, get_datos_faltantes, get_completitud_stats, reemplazar_marcadores
from . import demanda_estado as estado_demanda_mod
from . import asistente_ia as asistente_ia_mod
from core.laboral.calculators import CONCEPTOS_DISPONIBLES


def _get_machotes_queryset():
    """Retorna Machotes activos ordenados: favoritos primero, luego por orden y nombre."""
    return Machote.objects.filter(activo=True).order_by('-favorito', 'orden', 'nombre')

from core.laboral.calculators import simular

from .conciliacion_automation import enviar_y_guardar as enviar_conciliacion
from .conciliacion_automation import _validar_curp, CurpInvalidoError, screenshots_a_urls
from .tasks import ejecutar_conciliacion as ejecutar_conciliacion_task
from config.settings import _celery_disponible


# ─── Mixins ────────────────────────────────────────────────────────────────

class AsesorOnlyMixin(UserPassesTestMixin):
    """Restringe acceso a usuarios con rol asesor."""
    def test_func(self):
        return hasattr(self.request.user, 'profile') and self.request.user.profile.rol == 'asesor'


class AdminOrSuperOnlyMixin(UserPassesTestMixin):
    """Restringe acceso a administrativos y superadmin."""
    def test_func(self):
        return hasattr(self.request.user, 'profile') and self.request.user.profile.rol in ['admin', 'superadmin']


class StaffRequiredMixin(UserPassesTestMixin):
    """Cualquier usuario autenticado del sistema."""
    def test_func(self):
        return self.request.user.is_authenticated


# Mapeo slug de OFICINA_CHOICES → nombre legible del catálogo Office
# Usado para filtrar Agreement/Commission por oficina cuando el filtro
# viene del select del reporte (slug) pero el modelo Office usa nombre.
OFICINA_SLUG_A_NOMBRE = dict(Cliente.OFICINA_CHOICES)


def _filtro_oficina_office(qs, oficina_filtro):
    """Filtra un queryset de finanzas que usa ForeignKey a Office, usando el slug de OFICINA_CHOICES."""
    if not oficina_filtro:
        return qs
    nombre = OFICINA_SLUG_A_NOMBRE.get(oficina_filtro, oficina_filtro)
    return qs.filter(oficina__nombre__iexact=nombre)


# ─── Helpers ───────────────────────────────────────────────────────────────

def get_expedientes_queryset(user):
    """Retorna queryset de expedientes según el rol del usuario."""
    if hasattr(user, 'profile') and user.profile.rol in ['admin', 'superadmin', 'abogada']:
        return Expediente.objects.select_related('cliente', 'asesor').all()
    return Expediente.objects.select_related('cliente', 'asesor').filter(asesor=user)


def get_clientes_queryset(user):
    """Retorna queryset de clientes según el rol."""
    if hasattr(user, 'profile') and user.profile.rol in ['admin', 'superadmin', 'abogada']:
        return Cliente.objects.all()
    # Asesores ven: clientes con expediente asignado O clientes que ellos crearon
    from django.db.models import Q
    return Cliente.objects.filter(
        Q(expediente__asesor=user) | Q(created_by=user)
    ).distinct()


ESTADO_COLORS = {
    'nuevo': 'bg-blue-100 text-blue-700',
    'solicitud': 'bg-purple-100 text-purple-700',
    'citatorio': 'bg-indigo-100 text-indigo-700',
    'audiencia': 'bg-yellow-100 text-yellow-700',
    'no_notificado': 'bg-red-100 text-red-700',
    'reprogramacion': 'bg-orange-100 text-orange-700',
    'convenio': 'bg-green-100 text-green-700',
    'sin_conciliacion': 'bg-gray-100 text-gray-700',
    'demanda': 'bg-rose-100 text-rose-700',
    'cerrado': 'bg-slate-100 text-slate-700',
}


# ─── Redirect ──────────────────────────────────────────────────────────────

@login_required
def dashboard_redirect(request):
    if hasattr(request.user, 'profile'):
        rol = request.user.profile.rol
        if rol == 'asesor':
            return redirect('dashboard_asesor')
        elif rol == 'abogada':
            return redirect('dashboard_abogada')
        elif rol == 'finanzas':
            return redirect('dashboard_financiero')
    return redirect('dashboard_admin')


# ─── Dashboards ────────────────────────────────────────────────────────────

class DashboardAsesorView(LoginRequiredMixin, TemplateView):
    template_name = 'expedientes/dashboard_asesor.html'

    def get(self, request, *args, **kwargs):
        if not hasattr(request.user, 'profile') or request.user.profile.rol != 'asesor':
            return redirect('dashboard_admin')
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        qs = Expediente.objects.filter(asesor=user)

        context['total_casos'] = qs.count()
        context['casos_activos'] = qs.exclude(estado='cerrado').count()
        context['casos_cerrados'] = qs.filter(estado='cerrado').count()
        context['proximas_audiencias'] = qs.filter(
            fecha_audiencia__isnull=False
        ).exclude(estado='cerrado').order_by('fecha_audiencia')[:5]
        context['mis_casos'] = qs.order_by('-created_at')[:10]
        context['alertas'] = qs.filter(prioridad='alta', estado__in=['nuevo', 'solicitud', 'audiencia']).count()
        context['casos_pendientes'] = qs.filter(estado__in=['nuevo', 'solicitud']).count()

        # Proximas asesorias gratuitas
        context['proximas_asesorias'] = Cliente.objects.filter(
            asesoria_gratuita_agendada=True,
            fecha_asesoria_gratuita__isnull=False,
        ).order_by('fecha_asesoria_gratuita')[:10]

        # Avisos activos para todos (ordenados por prioridad: alta, media, baja)
        from django.db.models import Case, When, IntegerField, Value
        context['avisos'] = Aviso.objects.filter(activo=True).filter(
            Q(fecha_vencimiento__isnull=True) | Q(fecha_vencimiento__gte=timezone.now())
        ).annotate(
            prioridad_num=Case(
                When(prioridad='alta', then=Value(0)),
                When(prioridad='media', then=Value(1)),
                When(prioridad='baja', then=Value(2)),
                output_field=IntegerField(),
            )
        ).order_by('prioridad_num', '-created_at')[:10]

        context['ESTADO_COLORS'] = ESTADO_COLORS
        return context


class DashboardAdminView(LoginRequiredMixin, StaffRequiredMixin, TemplateView):
    template_name = 'expedientes/dashboard_admin.html'

    def get(self, request, *args, **kwargs):
        if hasattr(request.user, 'profile') and request.user.profile.rol == 'asesor':
            return redirect('dashboard_asesor')
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        qs = Expediente.objects.all()

        context['total_casos'] = qs.count()
        context['casos_activos'] = qs.exclude(estado='cerrado').count()
        context['casos_cerrados'] = qs.filter(estado='cerrado').count()
        context['convenios_count'] = qs.filter(estado='convenio').count()
        context['demandas_count'] = qs.filter(estado='demanda').count()

        montos = qs.aggregate(
            total_reclamado=Sum('monto_reclamado'),
            total_convenio=Sum('monto_convenio')
        )
        context['total_reclamado'] = montos['total_reclamado'] or 0
        context['total_convenio'] = montos['total_convenio'] or 0

        # Productividad por asesor
        asesores = User.objects.filter(profile__rol='asesor').annotate(
            total_casos=Count('expediente'),
            casos_activos=Count('expediente', filter=~Q(expediente__estado='cerrado')),
            casos_cerrados=Count('expediente', filter=Q(expediente__estado='cerrado')),
            convenios=Count('expediente', filter=Q(expediente__estado='convenio')),
        )
        context['asesores'] = asesores

        context['proximas_audiencias'] = qs.filter(
            fecha_audiencia__isnull=False,
        ).exclude(estado='cerrado').order_by('fecha_audiencia')[:10]

        context['ultimos_movimientos'] = Movimiento.objects.select_related(
            'expediente', 'usuario'
        ).order_by('-created_at')[:15]

        # Transferencias pendientes
        context['transferencias_pendientes'] = SolicitudTransferencia.objects.filter(
            estado='pendiente'
        ).select_related(
            'expediente', 'expediente__cliente', 'solicitante'
        ).order_by('-created_at')[:10]

        context['casos_por_estado'] = {
            label: qs.filter(estado=key).count()
            for key, label in Expediente.ESTADO_CHOICES
        }

        context['proximas_asesorias'] = Cliente.objects.filter(
            asesoria_gratuita_agendada=True,
            fecha_asesoria_gratuita__isnull=False,
        ).order_by('fecha_asesoria_gratuita')[:10]

        # Avisos activos ordenados por prioridad (alta, media, baja)
        from django.db.models import Case, When, IntegerField, Value
        context['avisos'] = Aviso.objects.filter(activo=True).filter(
            Q(fecha_vencimiento__isnull=True) | Q(fecha_vencimiento__gte=timezone.now())
        ).annotate(
            prioridad_num=Case(
                When(prioridad='alta', then=Value(0)),
                When(prioridad='media', then=Value(1)),
                When(prioridad='baja', then=Value(2)),
                output_field=IntegerField(),
            )
        ).order_by('prioridad_num', '-created_at')[:10]

        context['ESTADO_COLORS'] = ESTADO_COLORS

        return context


class DashboardAbogadaView(LoginRequiredMixin, TemplateView):
    """Entrada sencilla al asistente de demandas para el equipo jurídico."""
    template_name = 'expedientes/dashboard_abogada.html'

    def get(self, request, *args, **kwargs):
        if not hasattr(request.user, 'profile') or request.user.profile.rol != 'abogada':
            return redirect('dashboard_redirect')
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        if not hasattr(request.user, 'profile') or request.user.profile.rol != 'abogada':
            return HttpResponse('No tienes permiso para acceder a esta sección.', status=403)
        from .forms import NuevaDemandaForm
        from django.db import transaction
        form = NuevaDemandaForm(request.POST)
        if form.is_valid():
            with transaction.atomic():
                cliente = Cliente.objects.create(nombre=form.cleaned_data['nombre'], created_by=request.user)
                expediente = Expediente.objects.create(cliente=cliente, asesor=request.user)
                from .models import HojaPrestaciones
                HojaPrestaciones.objects.create(expediente=expediente)
            return redirect('demanda_asistente', pk=expediente.pk)
        return self.render_to_response(self.get_context_data(nueva_demanda_form=form))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from .forms import NuevaDemandaForm
        context.setdefault('nueva_demanda_form', NuevaDemandaForm())
        qs = get_expedientes_queryset(self.request.user)
        query = self.request.GET.get('q', '').strip()
        if query:
            qs = qs.filter(Q(numero__icontains=query) | Q(cliente__nombre__icontains=query))
        from django.core.paginator import Paginator
        context['expedientes'] = Paginator(qs.order_by('-created_at'), 20).get_page(self.request.GET.get('page'))
        context['q'] = query
        return context


# ─── Avisos Obligatorios (admin → usuarios) ──────────────────────────────

@login_required
@require_POST
def crear_aviso(request):
    """
    Crea un aviso desde el dashboard del admin.

    Al enviarse, aparece como modal bloqueante en TODA la app para cada
    usuario que aún no lo ha leído (context processor aviso_obligatorio_global).
    """
    if not hasattr(request.user, 'profile') or request.user.profile.rol not in ['admin', 'superadmin']:
        return JsonResponse({'error': 'No autorizado'}, status=403)

    titulo = (request.POST.get('titulo') or '').strip()
    contenido = (request.POST.get('contenido') or '').strip()
    prioridad = request.POST.get('prioridad', 'media')

    if not titulo:
        messages.error(request, 'El título del aviso es obligatorio.')
        return redirect('dashboard_admin')

    if prioridad not in dict(Aviso.PRIORIDAD_CHOICES):
        prioridad = 'media'

    # Fecha de vencimiento opcional (datetime-local del navegador, hora local)
    fecha_vencimiento = None
    raw_fecha = (request.POST.get('fecha_vencimiento') or '').strip()
    if raw_fecha:
        try:
            # fromisoformat acepta 2026-08-10T14:30 y 2026-08-10T14:30:00
            fecha_vencimiento = datetime.fromisoformat(raw_fecha)
            if 'T' not in raw_fecha:
                # Solo fecha (2026-08-10) → el aviso es válido todo ese día
                fecha_vencimiento = fecha_vencimiento.replace(hour=23, minute=59, second=59)
            # El navegador envía hora LOCAL (America/Mexico_City). Se hace aware
            # con la zona del sistema para guardarlo en UTC sin desfases (USE_TZ=True).
            # Nota: si el admin viaja con otra zona horaria del navegador, el
            # vencimiento puede desviarse algunas horas (limitación de datetime-local).
            fecha_vencimiento = timezone.make_aware(fecha_vencimiento)
        except (ValueError, OverflowError):
            messages.error(request, '⚠️ La fecha de vencimiento no tiene un formato válido. El aviso se publicó sin fecha de vencimiento.')
            fecha_vencimiento = None

    aviso = Aviso.objects.create(
        titulo=titulo,
        contenido=contenido,
        prioridad=prioridad,
        activo=True,
        fecha_vencimiento=fecha_vencimiento,
        creado_por=request.user,
    )
    # El creador no necesita leer su propio aviso
    aviso.leido_por.add(request.user)

    logger.info('Aviso creado por %s: %s', request.user.username, titulo)
    if fecha_vencimiento:
        messages.success(
            request,
            f'✅ Aviso "{titulo}" publicado. Aparecerá como mensaje obligatorio '
            f'hasta el {fecha_vencimiento.strftime("%d/%m/%Y %H:%M")}.'
        )
    else:
        messages.success(request, f'✅ Aviso "{titulo}" publicado. Aparecerá como mensaje obligatorio para todos los usuarios.')
    return redirect('dashboard_admin')


@login_required
@require_POST
def marcar_aviso_leido(request, aviso_pk):
    """Marca un aviso como leído para el usuario actual (botón "Entendido")."""
    aviso = get_object_or_404(Aviso, pk=aviso_pk, activo=True)
    aviso.leido_por.add(request.user)
    return JsonResponse({'ok': True, 'aviso': aviso.pk})


@login_required
def ajustes(request):
    """
    Módulo de Ajustes (ícono de engrane en el header).

    Incluye la sección de la Extensión de Chrome: token personal,
    descarga del paquete e instrucciones de instalación.
    """
    from accounts.models import UserProfile
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    if not profile.api_token:
        profile.save()
        profile.refresh_from_db()

    return render(request, 'expedientes/ajustes.html', {
        'token': profile.api_token,
        'tareas_pendientes': TareaConciliacion.objects.filter(
            expediente__in=get_expedientes_queryset(request.user),
            estado='pendiente',
        ).select_related('expediente', 'expediente__cliente').order_by('-created_at')[:10],
        'ESTADO_COLORS': ESTADO_COLORS,
    })

# ─── Búsqueda Global ───────────────────────────────────────────────────────

@login_required
def busqueda_global(request):
    q = request.GET.get('q', '').strip()
    resultados = None
    if q:
        expedientes = get_expedientes_queryset(request.user)
        resultados = expedientes.filter(
            Q(numero__icontains=q) |
            Q(cliente__nombre__icontains=q) |
            Q(cliente__empresa__icontains=q) |
            Q(cliente__telefono__icontains=q) |
            Q(cliente__curp__icontains=q) |
            Q(folio__icontains=q) |
            Q(estado__icontains=q)
        ).order_by('-created_at')[:20]

    return render(request, 'expedientes/busqueda_global.html', {
        'q': q,
        'resultados': resultados,
        'ESTADO_COLORS': ESTADO_COLORS,
    })


# ─── CRUD Expedientes ──────────────────────────────────────────────────────

class ExpedienteListView(LoginRequiredMixin, ListView):
    model = Expediente
    template_name = 'expedientes/expediente_list.html'
    paginate_by = 20

    def get_queryset(self):
        qs = get_expedientes_queryset(self.request.user)

        q = self.request.GET.get('q', '')
        estado = self.request.GET.get('estado', '')
        asesor_id = self.request.GET.get('asesor', '')
        oficina = self.request.GET.get('oficina', '')
        fecha_desde = self.request.GET.get('fecha_desde', '')
        fecha_hasta = self.request.GET.get('fecha_hasta', '')
        prioridad = self.request.GET.get('prioridad', '')

        if q:
            qs = qs.filter(
                Q(numero__icontains=q) |
                Q(cliente__nombre__icontains=q) |
                Q(cliente__curp__icontains=q) |
                Q(cliente__empresa__icontains=q) |
                Q(folio__icontains=q)
            )
        if estado:
            qs = qs.filter(estado=estado)
        if asesor_id:
            qs = qs.filter(asesor_id=asesor_id)
        if oficina:
            qs = qs.filter(cliente__oficina=oficina)
        if prioridad:
            qs = qs.filter(prioridad=prioridad)
        if fecha_desde:
            qs = qs.filter(created_at__date__gte=fecha_desde)
        if fecha_hasta:
            qs = qs.filter(created_at__date__lte=fecha_hasta)

        return qs.order_by('-created_at')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['estados'] = Expediente.ESTADO_CHOICES
        context['asesores_filtro'] = User.objects.filter(profile__rol='asesor')
        context['oficinas'] = Cliente.OFICINA_CHOICES
        context['filtros'] = {k: v for k, v in self.request.GET.items() if v}
        context['ESTADO_COLORS'] = ESTADO_COLORS
        return context


class ExpedienteCreateView(LoginRequiredMixin, CreateView):
    model = Expediente
    form_class = ExpedienteForm
    template_name = 'expedientes/expediente_form.html'
    success_url = reverse_lazy('expediente_list')

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        # Pre-seleccionar cliente si se pasa ?cliente=X
        cliente_id = self.request.GET.get('cliente')
        if cliente_id and not kwargs.get('data'):
            try:
                kwargs['initial'] = kwargs.get('initial', {})
                kwargs['initial']['cliente'] = int(cliente_id)
            except (ValueError, TypeError):
                pass
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        cliente_id = self.request.GET.get('cliente')
        if cliente_id:
            try:
                context['cliente_preseleccionado'] = Cliente.objects.get(pk=cliente_id)
            except Cliente.DoesNotExist:
                pass
        return context

    def form_valid(self, form):
        response = super().form_valid(form)
        registrar_movimiento(
            expediente=self.object,
            usuario=self.request.user,
            accion='creacion',
            detalle=f'Expediente creado por {self.request.user.get_full_name() or self.request.user.username}'
        )
        messages.success(self.request, f'✅ Expediente {self.object.numero} creado. Ahora puedes programar la audiencia.')

        # Si el usuario eligió "Crear y Enviar a Conciliación", redirigir al flujo de conciliación
        if self.request.POST.get('action') == 'crear_y_conciliar':
            messages.info(self.request, '🚀 Expediente creado. Ahora puedes enviar la solicitud al portal de conciliación.')
            return redirect('enviar_conciliacion_automation', pk=self.object.pk)

        return response


class ExpedienteDetailView(LoginRequiredMixin, DetailView):
    model = Expediente
    template_name = 'expedientes/expediente_detail.html'

    def get_queryset(self):
        return get_expedientes_queryset(self.request.user).prefetch_related(
            'whatsapp_mensajes',
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['documentos'] = self.object.documentos.all()
        context['movimientos'] = self.object.movimientos.select_related('usuario').all()[:30]
        context['notas_lista'] = self.object.notas_lista.select_related('usuario').all()[:20]
        context['documento_form'] = DocumentoForm()
        context['nota_form'] = NotaForm()
        context['transiciones_posibles'] = [
            (key, dict(Expediente.ESTADO_CHOICES)[key])
            for key in Expediente.TRANSICIONES.get(self.object.estado, [])
        ]
        context['transferencias'] = self.object.solicitudes_transferencia.select_related(
            'solicitante', 'resuelto_por', 'asesor_asignado'
        ).order_by('-created_at')

        # Tareas de conciliación (últimas 5)
        context['tareas_conciliacion'] = self.object.tareas_conciliacion.select_related(
            'usuario'
        ).order_by('-created_at')[:5]
        context['ESTADO_COLORS'] = ESTADO_COLORS
        return context


class ExpedienteUpdateView(LoginRequiredMixin, UpdateView):
    model = Expediente
    form_class = ExpedienteForm
    template_name = 'expedientes/expediente_form.html'

    def get_queryset(self):
        return get_expedientes_queryset(self.request.user)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        return kwargs

    def get_success_url(self):
        return reverse_lazy('expediente_detail', kwargs={'pk': self.object.pk})

    def form_valid(self, form):
        old_estado = self.object.estado
        response = super().form_valid(form)

        if old_estado != self.object.estado:
            registrar_movimiento(
                expediente=self.object,
                usuario=self.request.user,
                accion='cambio_estado',
                detalle=f'Estado cambiado de "{dict(Expediente.ESTADO_CHOICES)[old_estado]}" a "{self.object.get_estado_display()}"'
            )
        else:
            registrar_movimiento(
                expediente=self.object,
                usuario=self.request.user,
                accion='actualizacion',
                detalle='Expediente actualizado'
            )
        return response


# ─── Cambio de estado rápido (HTMX) ────────────────────────────────────────

@login_required
def cambiar_estado(request, pk):
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)

    if request.method == 'POST':
        nuevo_estado = request.POST.get('estado')
        if nuevo_estado and nuevo_estado in Expediente.TRANSICIONES.get(expediente.estado, []):
            old_label = expediente.get_estado_display()
            expediente.estado = nuevo_estado
            expediente.save()
            registrar_movimiento(
                expediente=expediente,
                usuario=request.user,
                accion='cambio_estado',
                detalle=f'Estado cambiado de "{old_label}" a "{expediente.get_estado_display()}"'
            )
            return JsonResponse({
                'success': True,
                'estado': expediente.get_estado_display(),
                'estado_key': expediente.estado,
            })

    return JsonResponse({'success': False, 'error': 'Transición no permitida'}, status=400)


# ─── Fecha de Audiencia ────────────────────────────────────────────────────

# Estados desde los que se puede agendar (o reagendar) la audiencia.
ESTADOS_AGENDAR_AUDIENCIA = (
    'nuevo', 'solicitud', 'citatorio', 'audiencia', 'no_notificado',
    'reprogramacion', 'convenio', 'sin_conciliacion', 'demanda',
)


def _ruta_a_audiencia(estado):
    """Estados intermedios para llegar a 'audiencia' respetando TRANSICIONES.

    Tras presentar la solicitud el centro entrega el citatorio con la fecha,
    así que desde 'solicitud' se pasa por 'citatorio'.
    """
    ruta, actual = [], estado
    while actual != 'audiencia':
        siguientes = Expediente.TRANSICIONES.get(actual, [])
        if 'audiencia' in siguientes:
            siguiente = 'audiencia'
        elif actual == 'nuevo':
            siguiente = 'solicitud'
        elif actual == 'solicitud':
            siguiente = 'citatorio'
        else:
            return None
        ruta.append(siguiente)
        actual = siguiente
    return ruta


@login_required
@require_POST
def registrar_fecha_audiencia(request, pk):
    """Registra la fecha/hora de audiencia que el centro de conciliación asignó.

    Opcionalmente guarda el citatorio (PDF/imagen) y deja el expediente en
    'Audiencia programada', con lo que aparece en el calendario y en los
    recordatorios.
    """
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)

    if expediente.estado not in ESTADOS_AGENDAR_AUDIENCIA:
        messages.error(request, f'No se puede agendar audiencia en estado "{expediente.get_estado_display()}".')
        return redirect('expediente_detail', pk=expediente.pk)

    try:
        fecha = datetime.strptime(request.POST.get('fecha', ''), '%Y-%m-%d').date()
        hora = datetime.strptime(request.POST.get('hora', ''), '%H:%M').time()
    except ValueError:
        messages.error(request, 'Indica la fecha y la hora de la audiencia.')
        return redirect('expediente_detail', pk=expediente.pk)

    citatorio = request.FILES.get('citatorio')
    if citatorio:
        ext = Path(citatorio.name).suffix.lower()
        if ext not in ('.pdf', '.jpg', '.jpeg', '.png'):
            messages.error(request, 'El citatorio debe ser PDF o imagen (JPG/PNG).')
            return redirect('expediente_detail', pk=expediente.pk)
        if citatorio.size > 10 * 1024 * 1024:
            messages.error(request, 'El citatorio es demasiado grande (máximo 10 MB).')
            return redirect('expediente_detail', pk=expediente.pk)

    ruta = _ruta_a_audiencia(expediente.estado)
    if ruta is None:
        messages.error(request, 'El estado actual no permite programar audiencia.')
        return redirect('expediente_detail', pk=expediente.pk)

    fecha_audiencia = timezone.make_aware(datetime.combine(fecha, hora))
    anterior = expediente.fecha_audiencia
    estado_anterior = expediente.get_estado_display()

    with transaction.atomic():
        expediente.fecha_audiencia = fecha_audiencia
        expediente.proxima_accion = fecha
        # Nueva audiencia: el resultado de la anterior ya no aplica
        expediente.resultado_audiencia = None
        if not ruta:
            expediente.save()
        # Cada paso se guarda por separado: Expediente.clean() valida la
        # transición contra el estado guardado en BD.
        for estado in ruta:
            expediente.estado = estado
            expediente.save()

        if citatorio:
            Documento.objects.create(
                expediente=expediente,
                archivo=citatorio,
                descripcion=f'Citatorio - Audiencia {fecha_audiencia:%d/%m/%Y %H:%M}',
                tipo='citatorio',
                subido_por=request.user,
            )

    cuando = f'{fecha_audiencia:%d/%m/%Y} a las {fecha_audiencia:%H:%M}'
    if anterior:
        detalle = (f'Audiencia reagendada: de {timezone.localtime(anterior):%d/%m/%Y %H:%M} '
                   f'al {fecha_audiencia:%d/%m/%Y %H:%M}')
    else:
        detalle = f'Audiencia programada para el {cuando}'
    if ruta:
        detalle += f'. Estado cambiado de "{estado_anterior}" a "{expediente.get_estado_display()}"'
    registrar_movimiento(expediente=expediente, usuario=request.user,
                         accion='actualizacion', detalle=detalle)

    if fecha < timezone.localdate():
        messages.warning(request, f'Audiencia registrada para el {cuando}, pero esa fecha ya pasó. Verifícala.')
    else:
        messages.success(request, f'📅 Audiencia registrada para el {cuando}.')
    return redirect('expediente_detail', pk=expediente.pk)


# ─── Resultado de Audiencia ────────────────────────────────────────────────

@login_required
def registrar_resultado_audiencia(request, pk):
    """Registra el resultado de una audiencia y cambia el estado según corresponda."""
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)

    if request.method == 'POST':
        resultado = request.POST.get('resultado')

        mapeo_resultados = {
            'no_notificado': 'no_notificado',
            'convenio': 'convenio',
            'sin_conciliacion': 'sin_conciliacion',
            'inasistencia': 'no_notificado',
            'reprogramada': 'reprogramacion',
        }

        nuevo_estado = mapeo_resultados.get(resultado)
        if nuevo_estado and nuevo_estado in Expediente.TRANSICIONES.get(expediente.estado, []):
            old_label = expediente.get_estado_display()
            expediente.estado = nuevo_estado
            expediente.resultado_audiencia = resultado

            # Si es convenio, registrar monto
            if resultado == 'convenio':
                monto = request.POST.get('monto_convenio')
                if monto:
                    expediente.monto_convenio = monto

            expediente.save()

            registrar_movimiento(
                expediente=expediente,
                usuario=request.user,
                accion='resultado_audiencia',
                detalle=f'Resultado de audiencia: {dict(Expediente.RESULTADO_AUDIENCIA_CHOICES).get(resultado, resultado)}. '
                        f'Estado cambiado a "{expediente.get_estado_display()}"'
            )

            return redirect('expediente_detail', pk=expediente.pk)

        return JsonResponse({'success': False, 'error': 'Resultado no válido para el estado actual'}, status=400)

    return redirect('expediente_detail', pk=expediente.pk)


# ─── Clientes ──────────────────────────────────────────────────────────────

class ClienteListView(LoginRequiredMixin, ListView):
    model = Cliente
    template_name = 'expedientes/cliente_list.html'
    paginate_by = 20

    def get_queryset(self):
        qs = get_clientes_queryset(self.request.user)
        q = self.request.GET.get('q', '')
        if q:
            qs = qs.filter(
                Q(nombre__icontains=q) |
                Q(curp__icontains=q) |
                Q(empresa__icontains=q) |
                Q(telefono__icontains=q) |
                Q(email__icontains=q)
            )
        return qs.order_by('-created_at')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['filtros'] = {k: v for k, v in self.request.GET.items() if v}
        return context


class DemandadosAdicionalesMixin:
    """Formset de demandados adicionales en el alta/edición de cliente.

    El cliente y sus demandados se guardan juntos: si el formset trae errores
    se vuelve a mostrar el formulario sin guardar nada.
    """

    def get_demandados_formset(self):
        instancia = self.object or Cliente()
        if self.request.method == 'POST':
            # Un POST sin el formset (integraciones anteriores) no toca los
            # demandados adicionales existentes.
            if 'demandados-TOTAL_FORMS' not in self.request.POST:
                return None
            return DemandadoAdicionalFormSet(
                self.request.POST, instance=instancia, prefix='demandados')
        return DemandadoAdicionalFormSet(instance=instancia, prefix='demandados')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if context.get('demandados_formset') is None:
            context['demandados_formset'] = DemandadoAdicionalFormSet(
                instance=self.object or Cliente(), prefix='demandados')
        return context

    def procesar_post(self):
        form = self.get_form()
        formset = self.get_demandados_formset()
        if form.is_valid() and (formset is None or formset.is_valid()):
            return self.form_valid(form, formset)
        return self.render_to_response(
            self.get_context_data(form=form, demandados_formset=formset))

    def guardar_demandados(self, formset):
        """Guarda los demandados en el orden en que aparecen en pantalla."""
        orden = 0
        for f in formset.forms:
            if f in formset.deleted_forms:
                if f.instance.pk:
                    f.instance.delete()
                continue
            if not f.instance.pk and not f.has_changed():
                continue
            orden += 1
            demandado = f.save(commit=False)
            demandado.cliente = self.object
            demandado.orden = orden
            demandado.save()


class ClienteCreateView(LoginRequiredMixin, DemandadosAdicionalesMixin, CreateView):
    model = Cliente
    form_class = ClienteCapturaForm
    template_name = 'expedientes/cliente_form.html'

    def post(self, request, *args, **kwargs):
        self.object = None
        return self.procesar_post()

    def form_valid(self, form, formset=None):
        form.instance.created_by = self.request.user
        with transaction.atomic():
            self.object = form.save()
            if formset is not None:
                self.guardar_demandados(formset)

        # Crear expediente automáticamente y redirigir a conciliación
        cliente = self.object

        # Seleccionar asesor: si el usuario actual es asesor, usarlo;
        # si no (admin/superadmin), buscar un asesor disponible.
        asesor = self.request.user
        if not (hasattr(asesor, 'profile') and asesor.profile.rol == 'asesor'):
            asesor = User.objects.filter(profile__rol='asesor').first()
        if not asesor:
            # Si no hay ningún asesor disponible, guardar solo el cliente
            # y redirigir al detalle sin crear expediente automático
            messages.warning(
                self.request,
                f'✅ Cliente {cliente.nombre} registrado. '
                f'No se pudo crear expediente porque no hay asesores disponibles.',
            )
            return redirect('cliente_list')

        try:
            expediente = Expediente.objects.create(
                cliente=cliente,
                asesor=asesor,
                estado='solicitud',
                notas=f'Expediente creado automáticamente desde registro de cliente {cliente.nombre}',
            )
            registrar_movimiento(
                expediente=expediente,
                usuario=self.request.user,
                accion='creacion',
                detalle=f'Expediente creado automáticamente por {self.request.user.get_full_name() or self.request.user.username}'
            )
            messages.success(self.request, f'✅ Cliente {cliente.nombre} registrado. Expediente {expediente.numero} creado.')
            return redirect('expediente_detail', pk=expediente.pk)
        except Exception:
            logger.exception('No se pudo crear el expediente automático para el cliente %s', cliente.pk)
            messages.warning(
                self.request,
                f'✅ Cliente {cliente.nombre} registrado. '
                f'Pero no se pudo crear el expediente automático. Contacta a soporte.',
            )
            return redirect('cliente_list')

    def get_success_url(self):
        # No se usa porque form_valid ya hace redirect
        return reverse_lazy('cliente_list')


class ClienteUpdateView(LoginRequiredMixin, DemandadosAdicionalesMixin, UpdateView):
    model = Cliente
    form_class = ClienteCapturaForm
    template_name = 'expedientes/cliente_form.html'
    success_url = reverse_lazy('cliente_list')

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        return self.procesar_post()

    def form_valid(self, form, formset=None):
        with transaction.atomic():
            response = super().form_valid(form)
            if formset is not None:
                self.guardar_demandados(formset)
        return response

    def get(self, request, *args, **kwargs):
        try:
            return super().get(request, *args, **kwargs)
        except Http404:
            raise
        except Exception as exc:
            logger.exception('Error al renderizar formulario de edición de cliente')
            messages.error(
                request,
                'No se pudo cargar el formulario. Intenta de nuevo o contacta a soporte.',
            )
            return redirect('cliente_list')


@login_required
def buscar_empresas_catalogo(request):
    """
    Búsqueda AJAX en el catálogo de empresas (Empresa) para autocompletar
    el formulario del cliente: al elegir una empresa del catálogo se
    rellenan la razón social, teléfono, domicilio y tipo de persona.
    """
    from .management.commands.importar_clt import _normalizar
    # Normalizar la consulta (mayúsculas, sin acentos) para que coincida
    # con los nombres normalizados del catálogo ("soriana"/"Soríana" → "SORIANA")
    try:
        q = _normalizar(request.GET.get('q', ''))
    except Exception as exc:
        logger.exception('Error normalizando búsqueda de empresas')
        return JsonResponse({'resultados': [], 'error': 'No se pudo procesar la búsqueda.'})
    resultados = []
    if len(q) >= 2:
        try:
            resultados = [
                {
                    'id': e.pk,
                    'nombre': e.nombre,
                    'domicilio': e.domicilio,
                    'telefono': e.telefono,
                    'tipo_persona': e.tipo_persona,
                    'abogado': e.abogado or '',
                    'calle': e.domicilio_calle,
                    'numero': e.domicilio_numero,
                    'colonia': e.domicilio_colonia,
                    'cp': e.domicilio_cp,
                }
                for e in Empresa.objects.filter(nombre__icontains=q).order_by('nombre')[:8]
            ]
        except Exception as exc:
            logger.exception('Error consultando catálogo de empresas')
            return JsonResponse({'resultados': [], 'error': 'No se pudo consultar el catálogo.'})
    return JsonResponse({'resultados': resultados})


# ─── Documentos ────────────────────────────────────────────────────────────

@login_required
def subir_documento(request, pk):
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)
    if request.method == 'POST':
        form = DocumentoForm(request.POST, request.FILES)
        if form.is_valid():
            doc = form.save(commit=False)
            doc.expediente = expediente
            doc.subido_por = request.user
            doc.save()
            registrar_movimiento(
                expediente=expediente,
                usuario=request.user,
                accion='subida_documento',
                detalle=f'Documento subido: {doc.descripcion} ({doc.get_tipo_display()})'
            )
            messages.success(request, 'Documento subido correctamente.')
    return redirect('expediente_detail', pk=pk)


@login_required
@require_POST
def subir_comprobante(request, pk):
    """Sube un comprobante (convenio o pago) a un expediente."""
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)
    tipo = request.POST.get('tipo', '')  # 'convenio' o 'pago'
    archivo = request.FILES.get('archivo')

    if not archivo or tipo not in ('convenio', 'pago'):
        messages.error(request, 'Datos inválidos.')
        return redirect('expediente_detail', pk=pk)

    if tipo == 'convenio':
        expediente.comprobante_convenio = archivo
    else:
        expediente.comprobante_pago = archivo
    expediente.save()

    registrar_movimiento(
        expediente=expediente,
        usuario=request.user,
        accion='subida_documento',
        detalle=f'Comprobante de {tipo} subido: {archivo.name}'
    )
    messages.success(request, f'Comprobante de {tipo} subido correctamente.')
    return redirect('expediente_detail', pk=pk)


@login_required
def eliminar_documento(request, pk):
    doc = get_object_or_404(Documento, pk=pk)
    expediente = doc.expediente

    user = request.user
    if not (hasattr(user, 'profile') and user.profile.rol in ['admin', 'superadmin']):
        if expediente.asesor != user:
            return HttpResponse('No autorizado', status=403)

    doc.delete()
    registrar_movimiento(
        expediente=expediente,
        usuario=request.user,
        accion='actualizacion',
        detalle='Documento eliminado'
    )
    return redirect('expediente_detail', pk=expediente.pk)


# ─── Notas ─────────────────────────────────────────────────────────────────

@login_required
def agregar_nota(request, pk):
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)
    if request.method == 'POST':
        form = NotaForm(request.POST)
        if form.is_valid():
            nota = form.save(commit=False)
            nota.expediente = expediente
            nota.usuario = request.user
            nota.save()
            registrar_movimiento(
                expediente=expediente,
                usuario=request.user,
                accion='nota_agregada',
                detalle=f'Nota agregada: {nota.contenido[:100]}...'
            )
    return redirect('expediente_detail', pk=expediente.pk)


# ─── Calendario ────────────────────────────────────────────────────────────

@login_required
def calendario_audiencias(request):
    qs = get_expedientes_queryset(request.user)

    # Filtros
    asesor_id = request.GET.get('asesor', '')
    estado = request.GET.get('estado', '')
    vista = request.GET.get('vista', 'planner')

    if asesor_id:
        qs = qs.filter(asesor_id=asesor_id)
    if estado:
        qs = qs.filter(estado=estado)

    eventos = qs.filter(
        fecha_audiencia__isnull=False
    ).exclude(estado='cerrado')

    eventos_json = []
    for e in eventos.select_related('cliente', 'asesor'):
        eventos_json.append({
            'id': e.id,
            'title': f"{e.numero} - {e.cliente.nombre}",
            'start': e.fecha_audiencia.isoformat() if e.fecha_audiencia else None,
            'url': reverse_lazy('expediente_detail', kwargs={'pk': e.id}),
            'backgroundColor': {
                'audiencia': '#eab308',
                'no_notificado': '#ef4444',
                'reprogramacion': '#f97316',
                'convenio': '#22c55e',
            }.get(e.estado, '#3b82f6'),
            'borderColor': '#fff',
            'textColor': {
                'audiencia': '#854d0e',
                'no_notificado': '#fff',
                'reprogramacion': '#fff',
                'convenio': '#fff',
            }.get(e.estado, '#fff'),
        })

    # ── Planner context ──────────────────────────────────────────────
    hoy = timezone.now()
    # Soporte para navegación de semanas
    semana_offset = int(request.GET.get('semana', 0))
    inicio_semana = hoy - timedelta(days=hoy.weekday()) + timedelta(weeks=semana_offset)
    dias_semana = []
    nombres_dias_es = ['Lunes', 'Martes', 'Miércoles', 'Jueves', 'Viernes']  # 5-column design
    for i in range(5):  # Mon-Fri (user's design)
        dia = inicio_semana + timedelta(days=i)
        dias_semana.append({
            'fecha': dia,
            'numero': dia.day,
            'nombre': nombres_dias_es[i],
            'eventos': [],
        })

    # Agrupar eventos por día de la semana (Mon-Wed)
    for e in eventos.select_related('cliente', 'asesor').order_by('fecha_audiencia'):
        if e.fecha_audiencia:
            dia_evento = e.fecha_audiencia.weekday()
            if dia_evento < 5:  # Mon-Fri (0=Lun, 1=Mar, 2=Mie, 3=Jue, 4=Vie)
                dias_semana[dia_evento]['eventos'].append(e)

    mes_nombre = ['Enero', 'Febrero', 'Marzo', 'Abril', 'Mayo', 'Junio',
                  'Julio', 'Agosto', 'Septiembre', 'Octubre', 'Noviembre', 'Diciembre']
    context_planner = {
        'dias_semana': dias_semana,
        'mes_actual': mes_nombre[inicio_semana.month - 1],
        'anio_actual': inicio_semana.year,
        'semana_actual': inicio_semana.isocalendar()[1],
        'semana_offset': semana_offset,
        'semana_anterior': semana_offset - 1,
        'semana_siguiente': semana_offset + 1,
        'inicio_semana': inicio_semana,
    }

    return render(request, 'expedientes/calendario.html', {
        'eventos_json': eventos_json,
        'eventos': eventos.order_by('fecha_audiencia')[:30],
        'asesores_filtro': User.objects.filter(profile__rol='asesor'),
        'estados_filtro': Expediente.ESTADO_CHOICES,
        'filtros': {'asesor': asesor_id, 'estado': estado, 'vista': vista},
        'vista_actual': vista,
        'ESTADO_COLORS': ESTADO_COLORS,
        **context_planner,
    })


# ─── Reportes ──────────────────────────────────────────────────────────────

@login_required
def exportar_excel(request):
    """Exporta expedientes a Excel con filtros opcionales.

    Soporta los mismos filtros que reportes_admin:
      oficina, estado, asesor, fecha_desde, fecha_hasta
    Exporta 3 hojas: Expedientes, Convenios, Comisiones.
    """
    try:
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

        # ── Filtros (mismos que reportes_admin) ──────────────────────
        oficina_filtro = request.GET.get('oficina', '')
        estado_filtro = request.GET.get('estado', '')
        asesor_filtro = request.GET.get('asesor', '')
        fecha_desde = request.GET.get('fecha_desde', '')
        fecha_hasta = request.GET.get('fecha_hasta', '')

        wb = openpyxl.Workbook()

        header_font = Font(bold=True, color='FFFFFF', size=11)
        header_fill = PatternFill(start_color='1F2937', end_color='1F2937', fill_type='solid')
        header_alignment = Alignment(horizontal='center', vertical='center')
        thin_border = Border(
            left=Side(style='thin'), right=Side(style='thin'),
            top=Side(style='thin'), bottom=Side(style='thin'),
        )

        def _write_headers(ws, headers):
            for col, header in enumerate(headers, 1):
                cell = ws.cell(row=1, column=col, value=header)
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = header_alignment
                cell.border = thin_border

        # ── Hoja 1: Expedientes ─────────────────────────────────────
        ws = wb.active
        ws.title = 'Expedientes'
        headers_exp = ['N° Exp', 'Cliente', 'CURP', 'Empresa', 'Asesor', 'Oficina',
                        'Estado', 'Monto Reclamado', 'Monto Convenio', 'Fecha Audiencia',
                        'Tipo Despido', 'Folio', 'Próxima Acción', 'Creado']
        _write_headers(ws, headers_exp)

        qs = get_expedientes_queryset(request.user).select_related('cliente', 'asesor')
        if oficina_filtro:
            qs = qs.filter(cliente__oficina=oficina_filtro)
        if estado_filtro:
            qs = qs.filter(estado=estado_filtro)
        if asesor_filtro:
            qs = qs.filter(asesor_id=asesor_filtro)
        if fecha_desde:
            qs = qs.filter(created_at__date__gte=fecha_desde)
        if fecha_hasta:
            qs = qs.filter(created_at__date__lte=fecha_hasta)

        for i, exp in enumerate(qs, 2):
            ws.cell(row=i, column=1, value=exp.numero).border = thin_border
            ws.cell(row=i, column=2, value=exp.cliente.nombre).border = thin_border
            ws.cell(row=i, column=3, value=exp.cliente.curp).border = thin_border
            ws.cell(row=i, column=4, value=exp.cliente.empresa).border = thin_border
            ws.cell(row=i, column=5, value=exp.asesor.get_full_name() or exp.asesor.username).border = thin_border
            ws.cell(row=i, column=6, value=exp.cliente.get_oficina_display()).border = thin_border
            ws.cell(row=i, column=7, value=exp.get_estado_display()).border = thin_border
            ws.cell(row=i, column=8, value=float(exp.monto_reclamado or 0)).border = thin_border
            ws.cell(row=i, column=9, value=float(exp.monto_convenio or 0)).border = thin_border
            ws.cell(row=i, column=10, value=exp.fecha_audiencia.strftime('%d/%m/%Y %H:%M') if exp.fecha_audiencia else '').border = thin_border
            ws.cell(row=i, column=11, value=exp.get_tipo_despido_display() if exp.tipo_despido else '').border = thin_border
            ws.cell(row=i, column=12, value=exp.folio or '').border = thin_border
            ws.cell(row=i, column=13, value=exp.proxima_accion.strftime('%d/%m/%Y') if exp.proxima_accion else '').border = thin_border
            ws.cell(row=i, column=14, value=exp.created_at.strftime('%d/%m/%Y')).border = thin_border

        for col in range(1, len(headers_exp) + 1):
            ws.column_dimensions[chr(64 + col)].width = 20

        # ── Hoja 2: Convenios ──────────────────────────────────────
        try:
            from finanzas.models import Agreement
            ws_convenios = wb.create_sheet('Convenios')
            headers_conv = ['Fecha', 'Cliente', 'Empresa', 'Oficina', 'Monto Convenio',
                            'Honorarios', 'Estado', 'Responsable', 'Notas']
            _write_headers(ws_convenios, headers_conv)

            ag_qs = Agreement.objects.select_related('cliente', 'oficina', 'responsable').order_by('-fecha')
            ag_qs = _filtro_oficina_office(ag_qs, oficina_filtro)
            if fecha_desde:
                ag_qs = ag_qs.filter(fecha__gte=fecha_desde)
            if fecha_hasta:
                ag_qs = ag_qs.filter(fecha__lte=fecha_hasta)

            for i, ag in enumerate(ag_qs, 2):
                ws_convenios.cell(row=i, column=1, value=ag.fecha.strftime('%d/%m/%Y')).border = thin_border
                ws_convenios.cell(row=i, column=2, value=ag.cliente.nombre).border = thin_border
                ws_convenios.cell(row=i, column=3, value=ag.empresa).border = thin_border
                ws_convenios.cell(row=i, column=4, value=str(ag.oficina)).border = thin_border
                ws_convenios.cell(row=i, column=5, value=float(ag.monto_convenio)).border = thin_border
                ws_convenios.cell(row=i, column=6, value=float(ag.honorarios)).border = thin_border
                ws_convenios.cell(row=i, column=7, value=ag.get_estado_display()).border = thin_border
                ws_convenios.cell(row=i, column=8, value=ag.responsable.get_full_name() or ag.responsable.username).border = thin_border
                ws_convenios.cell(row=i, column=9, value=ag.notas or '').border = thin_border

            for col in range(1, len(headers_conv) + 1):
                ws_convenios.column_dimensions[chr(64 + col)].width = 20
        except Exception:
            pass

        # ── Hoja 3: Comisiones ─────────────────────────────────────
        try:
            from finanzas.models import Commission
            ws_comisiones = wb.create_sheet('Comisiones')
            headers_com = ['Fecha', 'Asesor', 'Expediente', 'Oficina', 'Monto Convenio',
                           '% Comisión', 'Monto Comisión', 'Estado', 'Fecha Pago']
            _write_headers(ws_comisiones, headers_com)

            com_qs = Commission.objects.select_related('asesor', 'oficina', 'expediente').order_by('-fecha')
            com_qs = _filtro_oficina_office(com_qs, oficina_filtro)
            if asesor_filtro:
                com_qs = com_qs.filter(asesor_id=asesor_filtro)
            if fecha_desde:
                com_qs = com_qs.filter(fecha__gte=fecha_desde)
            if fecha_hasta:
                com_qs = com_qs.filter(fecha__lte=fecha_hasta)

            for i, com in enumerate(com_qs, 2):
                ws_comisiones.cell(row=i, column=1, value=com.fecha.strftime('%d/%m/%Y')).border = thin_border
                ws_comisiones.cell(row=i, column=2, value=com.asesor.get_full_name() or com.asesor.username).border = thin_border
                ws_comisiones.cell(row=i, column=3, value=com.expediente.numero).border = thin_border
                ws_comisiones.cell(row=i, column=4, value=str(com.oficina)).border = thin_border
                ws_comisiones.cell(row=i, column=5, value=float(com.monto_convenio)).border = thin_border
                ws_comisiones.cell(row=i, column=6, value=float(com.porcentaje)).border = thin_border
                ws_comisiones.cell(row=i, column=7, value=float(com.monto_comision)).border = thin_border
                ws_comisiones.cell(row=i, column=8, value=com.get_estado_display()).border = thin_border
                ws_comisiones.cell(row=i, column=9, value=com.fecha_pago.strftime('%d/%m/%Y') if com.fecha_pago else '').border = thin_border

            for col in range(1, len(headers_com) + 1):
                ws_comisiones.column_dimensions[chr(64 + col)].width = 20
        except Exception:
            pass

        # ── Respuesta ──────────────────────────────────────────────
        response = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        response['Content-Disposition'] = f'attachment; filename=reportes_{datetime.now().strftime("%Y%m%d")}.xlsx'
        wb.save(response)
        return response

    except ImportError:
        return HttpResponse('openpyxl no está instalado. Ejecute: pip install openpyxl', status=500)


@login_required
def generar_pdf_expediente(request, pk):
    """Genera PDF de un expediente."""
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)
    try:
        from weasyprint import HTML
        html_string = render_to_string('expedientes/pdf_expediente.html', {
            'expediente': expediente,
            'movimientos': expediente.movimientos.select_related('usuario').all()[:20],
            'documentos': expediente.documentos.all(),
            'hoy': timezone.now(),
        })
        response = HttpResponse(content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{expediente.numero}.pdf"'
        HTML(string=html_string).write_pdf(response)
        return response
    except ImportError:
        return HttpResponse('WeasyPrint no está instalado. Ejecute: pip install weasyprint', status=500)


# ─── WhatsApp ────────────────────────────────────────────────────────────

@login_required
@require_POST
def toggle_whatsapp_auto(request, pk):
    """
    Activa/desactiva las notificaciones automáticas de WhatsApp para un expediente.
    Usa el estandar de Django para checkboxes: presente en POST = checked (True).
    """
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)

    expediente.notificar_whatsapp_auto = 'notificar_whatsapp_auto' in request.POST

    # Guardar solo este campo (evita validacion de transiciones de estado)
    expediente.save(update_fields=['notificar_whatsapp_auto'])

    return JsonResponse({
        'success': True,
        'notificar_whatsapp_auto': expediente.notificar_whatsapp_auto,
    })


@login_required
def whatsapp_enviar(request, pk):
    """Envía un mensaje de WhatsApp desde el expediente."""
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)

    if request.method == 'POST':
        form = WhatsAppMessageForm(request.POST)
        if form.is_valid():
            msg = form.save(commit=False)
            msg.expediente = expediente
            msg.enviado_por = request.user

            destino = msg.destino or expediente.cliente.whatsapp or expediente.cliente.telefono
            msg.destino = destino

            # Enviar el mensaje
            resultado = enviar_whatsapp(destino, msg.mensaje, via=msg.via)

            msg.link_generado = resultado.get('link', '')
            msg.estado = 'enviado' if resultado['success'] else 'fallido'
            if not resultado['success']:
                msg.error_log = resultado.get('detail', '')
            msg.save()

            registrar_movimiento(
                expediente=expediente,
                usuario=request.user,
                accion='actualizacion',
                detalle=f'WhatsApp enviado: {msg.get_tipo_display()} a {msg.destino}'
            )

            messages.success(request, f'✅ Mensaje de WhatsApp listo. Abre el enlace: {msg.link_generado}')
            return redirect('expediente_detail', pk=expediente.pk)
        else:
            messages.error(request, 'Corrige los errores del formulario.')
    else:
        # Pre-llenar con datos del cliente
        destino = expediente.cliente.whatsapp or expediente.cliente.telefono
        form = WhatsAppMessageForm(initial={
            'destino': destino,
            'mensaje': renderizar_plantilla('seguimiento',
                cliente=expediente.cliente.nombre,
                asesor=request.user.get_full_name() or request.user.username,
                fecha=''),
        })

    return render(request, 'expedientes/whatsapp_form.html', {
        'form': form,
        'expediente': expediente,
        'plantillas': MENSAJES_TEMPLATE,
        'ESTADO_COLORS': ESTADO_COLORS,
    })


@login_required
def whatsapp_historial(request, pk):
    """Retorna el historial de WhatsApp como HTML parcial (HTMX)."""
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)
    mensajes = expediente.whatsapp_mensajes.all()[:20]

    return render(request, 'expedientes/whatsapp_historial.html', {
        'mensajes': mensajes,
        'expediente': expediente,
    })


@login_required
def whatsapp_plantilla(request, tipo):
    """Retorna el texto de una plantilla de mensaje en JSON."""
    plantilla = renderizar_plantilla(tipo,
        cliente='[Nombre del cliente]',
        asesor='[Nombre del asesor]',
        fecha='[Fecha]',
    )
    return JsonResponse({'mensaje': plantilla})


# ─── Cálculos Laborales ─────────────────────────────────────────────

@login_required
def calculo_laboral(request, pk):
    """
    Vista de cálculos laborales para un expediente.
    Crea el CalculoLaboral si no existe, recalcula si es necesario.
    """
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)

    # Obtener o crear el cálculo
    calculo, created = CalculoLaboral.objects.get_or_create(expediente=expediente)

    if request.method == 'POST':
        form = CalculoLaboralForm(request.POST, instance=calculo)
        if form.is_valid():
            calculo = form.save(commit=False)
            # Alinear los conceptos excluidos con la demanda (renuncia voluntaria)
            # y recalcular con los parámetros actualizados
            _aplicar_conceptos_excluidos(calculo, expediente)
            recalcular_calculo(calculo)
            calculo.requiere_revision = False
            calculo.save()

            registrar_movimiento(
                expediente=expediente,
                usuario=request.user,
                accion='actualizacion',
                detalle='Cálculo laboral recalculado'
            )
            messages.success(request, '✅ Cálculo laboral recalculado correctamente.')
            return redirect('calculo_laboral', pk=expediente.pk)
        else:
            messages.error(request, 'Corrige los errores del formulario.')
    else:
        # Alinear conceptos excluidos con la demanda y ver si cambió algo
        cambio_conceptos = _aplicar_conceptos_excluidos(calculo, expediente)
        # Si es nuevo, el cálculo está vacío o se alinearon conceptos, recalcular
        if created or calculo.total == 0 or cambio_conceptos:
            recalcular_calculo(calculo)
            calculo.save()
        form = CalculoLaboralForm(instance=calculo)

    # Obtener configuración legal activa
    config_legal = LegalConfig.get_active()

    # Verificar datos suficientes para calcular
    cliente = expediente.cliente
    datos_completos = all([
        cliente.fecha_ingreso,
        cliente.fecha_salida,
        cliente.salario and cliente.salario > 0,
    ])

    # Desglose del cálculo paraExplain los datos en pantalla: periodo laboral,
    # fracciones de cada concepto y topes aplicados. Es la misma salida que
    # devuelve `calcular_todo()`, sin recalcular.
    periodo = {}
    if datos_completos:
        desglose = calcular_desde_expediente(
            expediente,
            conceptos_seleccionados={
                f'incluir_{c["key"]}': getattr(calculo, f'incluir_{c["key"]}', True)
                for c in CONCEPTOS_DISPONIBLES
            },
            datos_extra=datos_extra_de(calculo),
        )
        if desglose.get('success'):
            periodo = {
                'aguinaldo': desglose['aguinaldo'],
                'vacaciones': desglose['vacaciones'],
                'horas_extras': dict(desglose['horas_extras'],
                                     anio_normativo=desglose['detalles']['anio_normativo']),
                'vacaciones_vencidas': desglose['vacaciones_vencidas'],
                'prima_antiguedad': desglose['prima_antiguedad'],
                'indemnizacion': desglose['indemnizacion'],
                'indemnizacion_20dias': desglose['indemnizacion_20dias'],
                'salario_diario': desglose['salario_diario'],
                'salario_diario_integrado': desglose['salario_diario_integrado'],
                'zona': desglose['zona'],
                'salario_minimo_zona': desglose['detalles']['salario_minimo_zona'],
                'laboral': desglose['periodo_laboral'],
            }

    return render(request, 'expedientes/calculo_laboral.html', {
        'form': form,
        'expediente': expediente,
        'calculo': calculo,
        'config_legal': config_legal,
        'periodo': periodo,
        'datos_completos': datos_completos,
        'simulacion_form': SimulacionForm(),
        'ESTADO_COLORS': ESTADO_COLORS,
        'es_nuevo': created,
    })


@login_required
def simulacion_rapida(request):
    """
    Simulación rápida de prestaciones vía AJAX/HTMX.
    Recibe datos por GET, devuelve HTML parcial con resultados.
    """
    if request.method == 'POST':
        form = SimulacionForm(request.POST)
        if form.is_valid():
            resultado = simular(
                salario=form.cleaned_data['salario'],
                fecha_ingreso=form.cleaned_data['fecha_ingreso'],
                fecha_salida=form.cleaned_data['fecha_salida'],
                periodo_pago=form.cleaned_data['periodo_pago'],
                zona=form.cleaned_data.get('zona_salarial') or 'frontera',
                jornada=form.cleaned_data.get('jornada') or 'diurna',
                tipo_despido=form.cleaned_data.get('tipo_despido') or None,
            )
            return render(request, 'expedientes/_simulacion_resultado.html', {
                'resultado': resultado,
            })
        else:
            return render(request, 'expedientes/_simulacion_resultado.html', {
                'resultado': {'success': False, 'error': 'Corrige los datos de la simulación'},
            })

    return render(request, 'expedientes/_simulacion_resultado.html', {
        'resultado': None,
    })


# ─── Solicitud de Conciliación ──────────────────────────────────────────

@login_required
def solicitud_conciliacion(request, pk):
    """Vista para llenar/editar el Formato para Iniciar la Solicitud de Conciliación."""
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)
    solicitud, created = SolicitudConciliacion.objects.get_or_create(expediente=expediente)

    if request.method == 'POST':
        form = SolicitudConciliacionForm(request.POST, instance=solicitud)
        if form.is_valid():
            form.save()
            registrar_movimiento(
                expediente=expediente,
                usuario=request.user,
                accion='actualizacion',
                detalle='Solicitud de conciliación actualizada'
            )
            messages.success(request, 'Solicitud de conciliación guardada correctamente.')
            return redirect('expediente_detail', pk=expediente.pk)
        else:
            messages.error(request, 'Corrige los errores del formulario.')
    else:
        form = SolicitudConciliacionForm(instance=solicitud)

    return render(request, 'expedientes/solicitud_conciliacion_form.html', {
        'form': form,
        'expediente': expediente,
        'solicitud': solicitud,
        'es_nueva': created,
        'ESTADO_COLORS': ESTADO_COLORS,
    })


# ─── Generador de Demanda (Editor WYSIWYG + Word) ───────────────────────

@login_required
def _puede_generar_documentos(request):
    """
    Helper: verifica si el usuario puede generar documentos legales.
    
    Tienen permiso:
    - Admin y Superadmin por defecto (su rol lo permite)
    - Cualquier usuario con el flag 'puede_generar_documentos' activado
      en su perfil (permiso granular por usuario)
    """
    if not hasattr(request.user, 'profile'):
        return False
    perfil = request.user.profile
    return perfil.rol in ['admin', 'superadmin', 'abogada'] or perfil.puede_generar_documentos


@login_required
def demanda_editor(request, pk):
    """Antes: editor Quill con el motor viejo (`demanda_generator`), plantillas y
    machotes. Producía un escrito distinto al que se revisa en el espacio
    Documento y los abogados no sabían cuál era la demanda buena.

    Ahora la única demanda es la de capítulos: esta URL se conserva para no
    romper enlaces guardados y lleva al espacio Documento.
    """
    if not _puede_generar_documentos(request):
        messages.error(request, 'No tienes permiso para generar documentos legales.')
        return redirect('dashboard_asesor')
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)
    return redirect(_url_espacio(expediente, 'documento'))


def _url_espacio(expediente, espacio):
    return (reverse('demanda_asistente', kwargs={'pk': expediente.pk})
            + f'?espacio={espacio}')


# Orden del botón «Siguiente» al pie de cada espacio. Jurisprudencia es
# opcional: no está en el camino, pero si se entra, sigue al documento.
SIGUIENTE_ESPACIO = {
    'datos': ('estrategia', 'Estrategia y prestaciones'),
    'estrategia': ('documento', 'Revisar la demanda'),
    'jurisprudencia': ('documento', 'Revisar la demanda'),
}


# ─── Acordeón de demanda (secciones en una sola página) ───────────────

# Campos del cliente por sección del acordeón
WIZARD_PASOS = {
    'trabajador': {
        'titulo': 'Trabajador (actor)',
        'descripcion': 'Nombre completo, CURP y contacto del trabajador.',
        'campos': ['nombre', 'curp', 'rfc', 'telefono', 'whatsapp', 'email',
                   'fecha_nacimiento', 'genero', 'como_supo', 'oficina',
                   # Proemio y hechos: nacionalidad y ciudad de contratación.
                   # El domicilio es el particular del trabajador; el proemio
                   # señala el del despacho para notificaciones.
                   'nacionalidad', 'ciudad', 'estado',
                   'direccion_calle', 'direccion_numero', 'direccion_colonia',
                   'direccion_cp'],
    },
    'laboral': {
        'titulo': 'Información laboral',
        'descripcion': 'Puesto, salario, jornada y fechas de ingreso/salida (requeridos para los cálculos).',
        'campos': ['puesto', 'salario', 'periodo_pago', 'horas_semanales', 'jornada',
                   'fecha_ingreso', 'fecha_salida', 'zona_salarial',
                   # Hechos del contrato y de la jornada en la demanda
                   'actividades', 'tipo_contrato',
                   'horario_entrada', 'horario_salida', 'dias_trabajo', 'dia_descanso',
                   'imss_confirmado', 'tuvo_imss', 'imss_salario_inferior', 'imss_salario_diario', 'imss_documento'],
    },
    'empresa': {
        'titulo': 'Empresa / Patrón (demandado)',
        'descripcion': 'Datos de la empresa a la que se demandará.',
        'campos': ['empresa', 'empresa_razon_social', 'empresa_actividad', 'tipo_persona_citado',
                   'empresa_telefono', 'empresa_calle', 'empresa_numero',
                   'empresa_colonia', 'empresa_cp', 'empresa_referencias'],
    },
    'despido': {
        'titulo': 'Despido, testigos y pruebas',
        'descripcion': 'Modalidad de la separación, circunstancias, testigos y documentos (prueba documental).',
        'campos': ['modalidad_despido', 'hubo_documento_despido', 'despido_comunicado_por',
                   'despido_lugar', 'despido_frase', 'despido_documento_motivo',
                   'despido_otra_modalidad', 'lugar_trabajo', 'accion_preferida',
                   'circunstancias_despido', 'testigos', 'documentos_prueba',
                   # Hechos condicionales de la demanda
                   'hora_despido', 'despido_persona_puesto',
                   'se_firmo_renuncia', 'hubo_ofrecimiento', 'monto_ofrecido',
                   'hubo_discriminacion', 'tipo_discriminacion', 'detalle_discriminacion'],
    },
}

# Datos críticos que NUNCA deben faltar en la demanda (verificación final)
CRITICOS_CLIENTE = [
    {'campo': 'nombre', 'label': 'Nombre completo del cliente'},
    {'campo': 'curp', 'label': 'CURP'},
    {'campo': 'salario', 'label': 'Salario'},
    {'campo': 'fecha_ingreso', 'label': 'Fecha de ingreso'},
    {'campo': 'fecha_salida', 'label': 'Fecha de salida / despido'},
]


# ─── Espacio de trabajo de la demanda ────────────────────────────────────────
#
# Bloques del escrito que la pantalla del documento muestra juntos. Cada
# entrada: (capítulo del estado, capítulos del motor que lo componen). El
# índice de capítulos se arma con esto, para que el orden sea el del escrito.
DOCUMENTO_BLOQUES = (
    ('proemio', ('encabezado', 'proemio')),
    ('demandados', ('demandados',)),
    ('prestaciones', ('prestaciones',)),
    ('jornada', ('jornada',)),
    ('hechos', ('hechos',)),
    ('pruebas', ('pruebas',)),
    ('derecho', ('derecho',)),
    ('jurisprudencia', ('jurisprudencia',)),
    ('firma', ('cierre',)),
)


def _bloques_demanda():
    """Título, descripción y espacio de cada bloque de captura."""
    bloques = {}
    for clave, info in WIZARD_PASOS.items():
        bloques[clave] = {
            'titulo': info['titulo'],
            'descripcion': info['descripcion'],
            'espacio': estado_demanda_mod.espacio_de_bloque(clave, 'datos'),
        }
    bloques['representacion'] = {
        'titulo': 'Representación legal',
        'descripcion': 'Apoderados con cédula y autorizados para oír notificaciones.',
        'espacio': 'datos',
    }
    bloques['imss'] = {
        'titulo': 'Registro ante el IMSS',
        'descripcion': 'Sólo se alega cuando el asesor lo confirma.',
        'espacio': 'estrategia',
    }
    bloques['prestaciones'] = {
        'titulo': 'Prestaciones por periodos',
        'descripcion': 'Captura los periodos y aprueba los importes que reclamará la demanda.',
        'espacio': 'estrategia',
    }
    return bloques


BLOQUES_DEMANDA = _bloques_demanda()


def _espacio_de(espacio, seccion):
    """Espacio activo: el pedido en la URL, el del bloque pedido o el primero."""
    claves = [clave for clave, _, _ in estado_demanda_mod.ESPACIOS]
    if espacio in claves:
        return espacio
    if seccion in ('documento', 'revision', 'firma'):
        return 'documento'
    if seccion:
        return estado_demanda_mod.espacio_de_bloque(seccion, 'datos')
    return 'datos'


def _calculo_listo(expediente, calculo=None) -> bool:
    """¿Los importes que usará la demanda están vigentes y aprobados?

    Con hoja de prestaciones manda la aprobación explícita del abogado. Sin
    hoja (flujo anterior) manda el cálculo determinista.
    """
    from .hoja_prestaciones import hoja_de, resultado_vigente
    hoja = hoja_de(expediente)
    if hoja:
        return resultado_vigente(expediente, hoja, aprobado=True) is not None
    if calculo is None:
        calculo = calculo_para_demanda(expediente)
    return bool(calculo.get('success'))


def _url_de_hueco(expediente):
    """Enlace de un hueco del documento al campo de captura que lo completa."""
    base = reverse('demanda_asistente', kwargs={'pk': expediente.pk})

    def url_de(requisito):
        return (f'{base}?espacio={requisito["espacio"]}'
                f'&seccion={requisito["bloque"]}#{requisito["ancla"]}')

    return url_de


# ─── Jurisprudencia del expediente ──────────────────────────────────────────

def _guardar_jurisprudencia(expediente, post):
    """Sincroniza la selección de tesis del expediente con lo enviado.

    La selección es explícita: lo que no viene marcado se quita.  Una tesis
    capturada para este caso se borra junto con su selección; una de la
    biblioteca sólo se desvincula.

    Returns:
        (form, errores): el formulario de la tesis nueva (con sus errores, si
        los hubo) y el dict de errores listo para la pantalla.
    """
    errores = {}
    form = JurisprudenciaForm(post, prefix='nueva')

    marcadas = set()
    for valor in post.getlist('tesis_lib'):
        try:
            marcadas.add(int(valor))
        except (TypeError, ValueError):
            continue

    actuales = {
        seleccion.jurisprudencia_id: seleccion
        for seleccion in expediente.tesis_en_demanda.select_related('jurisprudencia')
    }

    orden = max((s.orden for s in actuales.values()), default=0)
    for jurisprudencia_id in marcadas - set(actuales):
        jurisprudencia = Jurisprudencia.objects.filter(pk=jurisprudencia_id).first()
        if jurisprudencia is None:
            continue
        # Una tesis de otro expediente no se puede colar por POST.
        if jurisprudencia.expediente_id not in (None, expediente.pk):
            continue
        orden += 1
        TesisEnDemanda.objects.create(
            expediente=expediente, jurisprudencia=jurisprudencia, orden=orden)

    for jurisprudencia_id, seleccion in actuales.items():
        if jurisprudencia_id in marcadas:
            continue
        propia = seleccion.jurisprudencia.expediente_id == expediente.pk
        seleccion.delete()
        if propia:
            Jurisprudencia.objects.filter(pk=jurisprudencia_id).delete()

    for seleccion in expediente.tesis_en_demanda.select_related('jurisprudencia'):
        jurisprudencia_id = seleccion.jurisprudencia_id
        argumento = (post.get(f'argumento_{jurisprudencia_id}') or '').strip()
        orden_valor = (post.get(f'orden_{jurisprudencia_id}') or '').strip()
        actualizado = False
        if seleccion.argumento != argumento:
            seleccion.argumento = argumento
            actualizado = True
        if orden_valor.isdigit() and int(orden_valor) != seleccion.orden:
            seleccion.orden = int(orden_valor)
            actualizado = True
        if actualizado:
            seleccion.save(update_fields=['argumento', 'orden'])

    # Tesis nueva: el formulario se envía siempre, así que sólo se guarda si el
    # abogado escribió algo.
    rubro = (post.get('nueva-rubro') or '').strip()
    texto = (post.get('nueva-texto') or '').strip()
    if rubro or texto:
        if form.is_valid():
            nueva = form.save(commit=False)
            if post.get('nueva_guardar_en_biblioteca') not in ('on', '1', 'true', True):
                nueva.expediente = expediente
            nueva.save()
            TesisEnDemanda.objects.get_or_create(
                expediente=expediente, jurisprudencia=nueva,
                defaults={'orden': orden + 1})
        else:
            errores['jurisprudencia'] = [
                f'{campo}: {mensaje}'
                for campo, mensajes in form.errors.items()
                for mensaje in mensajes
            ]
    return form, errores


def _contexto_jurisprudencia(expediente, datos):
    """Biblioteca + selección del expediente, agrupadas por tema."""
    from .redaccion import jurisprudencia_html

    seleccion = {
        tesis.jurisprudencia_id: tesis
        for tesis in expediente.tesis_en_demanda.select_related('jurisprudencia')
    }
    biblioteca = list(Jurisprudencia.objects.filter(expediente__isnull=True, activa=True))
    propias = list(Jurisprudencia.objects.filter(expediente=expediente))
    # Una tesis desactivada que ya está en la demanda tiene que seguir viéndose:
    # si no, el abogado no podría quitarla y el escrito la imprimiría igual.
    visibles = {tesis.pk: tesis for tesis in biblioteca + propias}
    for elegida in seleccion.values():
        visibles.setdefault(elegida.jurisprudencia.pk, elegida.jurisprudencia)

    orden_temas = {clave: i for i, (clave, _) in
                   enumerate(Jurisprudencia.TEMA_CHOICES)}
    agrupadas = {}
    for tesis in visibles.values():
        grupo = agrupadas.setdefault(
            tesis.tema,
            {'tema': tesis.get_tema_display(), 'filas': []})
        elegida = seleccion.get(tesis.pk)
        grupo['filas'].append({
            'tesis': tesis,
            'seleccion': elegida,
            'argumento': elegida.argumento if elegida else '',
            'orden': elegida.orden if elegida else '',
            'propia': tesis.expediente_id is not None,
            'inactiva': not tesis.activa,
        })

    return {
        'tesis_por_tema': [agrupadas[clave] for clave in
                           sorted(agrupadas, key=lambda c: orden_temas.get(c, 99))],
        'biblioteca_total': len(biblioteca),
        'tesis_seleccionadas': len(seleccion),
        'jurisprudencia_preview': jurisprudencia_html(
            datos.get('jurisprudencia') or [], con_encabezado=False),
    }


def _es_booleano(form, campo) -> bool:
    """¿El campo del formulario es booleano (checkbox)?"""
    return bool(getattr(form.fields.get(campo), 'widget', None)) and \
        isinstance(getattr(form.fields.get(campo), 'widget', None), CheckboxInput)


def _verificar_datos_criticos(expediente):
    """Retorna la lista de datos críticos faltantes del cliente (vacía si todo completo)."""
    cliente = expediente.cliente
    faltantes = []
    for crit in CRITICOS_CLIENTE:
        valor = getattr(cliente, crit['campo'])
        completo = False
        if crit['campo'] == 'curp':
            completo = len(valor or '') >= 15
        elif crit['campo'] == 'salario':
            completo = valor is not None and valor > 0
        else:
            completo = bool(valor)
        if not completo:
            faltantes.append(crit)
    return faltantes


def _calculo_demanda_pendiente(expediente, resultado):
    """Compare the current engine output with the last saved calculation."""
    from .hoja_prestaciones import hoja_de, resultado_vigente
    hoja = hoja_de(expediente)
    if hoja:
        return resultado_vigente(expediente, hoja, aprobado=True) is None
    calculo = CalculoLaboral.objects.filter(expediente=expediente).first()
    if calculo is None or not resultado.get('success'):
        return False
    if calculo.requiere_revision:
        return True
    cliente = expediente.cliente
    if (calculo.salario_mensual != cliente.salario
            or calculo.fecha_ingreso != cliente.fecha_ingreso
            or calculo.fecha_salida != cliente.fecha_salida
            or calculo.zona_salarial != cliente.zona_salarial):
        return True
    for concepto in CONCEPTOS_DISPONIBLES:
        key = concepto['key']
        monto = resultado.get(key, {}).get('monto', 0)
        if abs(Decimal(str(monto)) - Decimal(str(getattr(calculo, key, 0)))) > Decimal('0.01'):
            return True
    return abs(Decimal(str(resultado['total'])) - calculo.total) > Decimal('0.01')


def _validar_captura_demanda(post, expediente):
    """Valida el accordion y devuelve (errores, datos) con lo que SÍ es guardable.

    `datos` contiene únicamente los campos válidos que pueden persistirse.  Un
    campo inválido ya no descarta el resto: se reporta en `errores` y se excluye
    de `datos`, de modo que la fecha de nacimiento (o cualquier otro dato) se
    guarda aunque un campo vecino venga mal capturado.
    """
    cliente = expediente.cliente
    form = ClienteForm(instance=cliente)
    errores, datos = {}, {}
    campos = [campo for paso in WIZARD_PASOS.values() for campo in paso['campos']]
    for campo in campos:
        if campo not in post and not _es_booleano(form, campo):
            continue
        try:
            valor = form.fields[campo].clean(post.get(campo, ''))
            datos[campo] = valor
            setattr(cliente, campo, valor)
        except ValidationError as exc:
            errores[campo] = getattr(exc, 'messages', [str(exc)])
    # Un PATCH parcial no debe desmarcar controles IMSS que no fueron enviados.
    if 'imss_present' not in post:
        for campo in ('imss_confirmado', 'tuvo_imss', 'imss_salario_inferior'):
            datos.pop(campo, None)
            setattr(cliente, campo, Cliente.objects.values_list(campo, flat=True).get(pk=cliente.pk))
    if cliente.imss_confirmado and not cliente.tuvo_imss:
        cliente.imss_salario_inferior = False
        cliente.imss_salario_diario = None
        cliente.imss_documento = ''
        datos.update(imss_salario_inferior=False, imss_salario_diario=None, imss_documento='')
    if cliente.imss_salario_inferior and (not cliente.imss_confirmado or not cliente.tuvo_imss):
        errores['imss_salario_inferior'] = ['Confirma primero que el trabajador estuvo dado de alta.']
    if cliente.imss_salario_diario is not None and cliente.imss_salario_diario <= 0:
        errores['imss_salario_diario'] = ['El salario registrado debe ser mayor que cero.']
        datos.pop('imss_salario_diario', None)
    tipo = post.get('tipo_despido') or expediente.tipo_despido or 'injustificado'
    if tipo not in dict(Expediente.TIPO_DESPIDO_CHOICES):
        errores['tipo_despido'] = ['Selecciona un tipo de despido válido.']
    else:
        expediente.tipo_despido = tipo
    if (cliente.fecha_ingreso and cliente.fecha_salida
            and cliente.fecha_salida < cliente.fecha_ingreso):
        errores['fecha_salida'] = ['La salida no puede ser anterior al ingreso.']
        # No persistir un par de fechas incoherente.
        datos.pop('fecha_ingreso', None)
        datos.pop('fecha_salida', None)
    if cliente.salario is not None and cliente.salario <= 0:
        errores['salario'] = ['El salario debe ser mayor que cero.']
        datos.pop('salario', None)

    # Validación del modelo (unicidad de CURP, etc.) limitada a lo que trae el
    # POST.  Cada campo que falle se aparta de `datos` en vez de bloquear todo.
    try:
        cliente.full_clean(exclude=[f.name for f in cliente._meta.fields
                                    if f.name not in datos])
    except ValidationError as exc:
        detalle = getattr(exc, 'message_dict', None)
        if detalle is None:
            # Error sin campo asociado (regla de modelo): no se puede atribuir a
            # un dato concreto, así que no se guarda nada.
            errores['__all__'] = getattr(exc, 'messages', [str(exc)])
            datos.clear()
        else:
            for campo, msgs in detalle.items():
                errores[campo] = msgs
                datos.pop(campo, None)
    return errores, datos


@login_required
@require_POST
@transaction.atomic
def demanda_vista_previa(request, pk):
    """Render unsaved capture data; persist only explicit draft-save requests."""
    if not _puede_generar_documentos(request):
        return JsonResponse({'error': 'No tienes permiso para generar documentos.'}, status=403)
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)
    if request.method == 'POST':
        expediente = get_object_or_404(get_expedientes_queryset(request.user).select_for_update(), pk=pk)
        expediente.cliente = Cliente.objects.select_for_update().get(pk=expediente.cliente_id)
    cliente = expediente.cliente
    errores, datos = _validar_captura_demanda(request.POST, expediente)
    from .hoja_prestaciones import formularios, validar_formularios, hoja_de, resultado_vigente
    from .models import HojaPrestaciones
    hoja_context = formularios(expediente, request.POST) if request.POST.get('hoja_calculos') == '1' else None
    datos_hoja = validar_formularios(expediente, hoja_context) if hoja_context else None
    expediente._constructor_calculos = bool(hoja_context)
    resultado = calculo_para_demanda(expediente)
    pendiente = _calculo_demanda_pendiente(expediente, resultado)
    guardar = request.POST.get('guardar_borrador') == '1'
    if guardar:
        from django.db import transaction
        with transaction.atomic():
            if datos:
                cliente.save(update_fields=list(datos))
            expediente.save(update_fields=['tipo_despido'])
            if pendiente:
                CalculoLaboral.objects.filter(expediente=expediente).update(requiere_revision=True)
            if datos_hoja is not None:
                hoja, _ = HojaPrestaciones.objects.get_or_create(expediente=expediente)
                if hoja.datos != datos_hoja:
                    hoja.datos = datos_hoja
                    hoja.aprobado_por = None
                    hoja.aprobado_en = None
                    hoja.save()
            hoja = hoja_de(expediente)
            if hoja and resultado_vigente(expediente, hoja) is None and hoja.aprobado_en:
                hoja.aprobado_en = None
                hoja.aprobado_por = None
                hoja.save(update_fields=['aprobado_en', 'aprobado_por'])
    if hoja_context:
        pendiente = resultado_vigente(expediente, aprobado=True) is None
    compacto = request.POST.get('compacto') == '1'
    respuesta = {
        'guardado': guardar,
        'calculo_pendiente': pendiente,
        'faltantes': [f['label'] for f in _verificar_datos_criticos(expediente)],
        'calculo_error': '' if hoja_context else (resultado.get('error', '') if not resultado.get('success') else ''),
    }
    if compacto:
        # Autoguardado de los espacios de captura: no hace falta el documento
        # completo, sólo el estado que mueve el semáforo de cada bloque.
        from .redaccion import datos_de_expediente
        info = estado_demanda_mod.estado(
            expediente, calculo_listo=_calculo_listo(expediente),
            datos=datos_de_expediente(expediente))
        respuesta['resumen'] = info['resumen']
        respuesta['por_bloque'] = info['por_bloque']
        respuesta['pendientes'] = [r['etiqueta'] for r in info['pendientes']]
    else:
        respuesta['html'] = generar_demanda_html(expediente)
    if hoja_context and datos_hoja is None:
        detalles = []
        for key in ('captura_prestaciones', 'semanas_formset', 'vacaciones_formset'):
            obj = hoja_context[key]
            if hasattr(obj, 'forms'):
                detalles.extend(str(message) for row in obj.forms for messages_ in row.errors.values() for message in messages_)
                detalles.extend(str(message) for message in obj.non_form_errors())
            else:
                detalles.extend(str(message) for messages_ in obj.errors.values() for message in messages_)
        errores['prestaciones'] = detalles or ['Completa y revisa los periodos de prestaciones.']
        respuesta['guardado'] = False
    if errores:
        # Se guardó lo válido y se reportan los campos que no se aplicaron, para
        # que el asesor sepa exactamente qué falta sin perder el resto del captura.
        respuesta['errores'] = errores
        respuesta['guardado'] = guardar and bool(datos) and (not hoja_context or datos_hoja is not None)
    return JsonResponse(respuesta)


@login_required
@transaction.atomic
def demanda_asistente(request, pk):
    """Espacio de trabajo de la demanda: datos · estrategia · jurisprudencia ·
    documento · asistente.

    Cinco espacios con URL propia (`?espacio=`), cada uno con los bloques que le
    pertenecen, en lugar de un solo acordeón de siete bloques donde todo estaba
    en todas partes:

      · datos          — actor, relación laboral, patrón y representación.
      · estrategia     — modalidad de la separación, acción del art. 48, IMSS,
                         hechos condicionales y prestaciones por periodos.
      · jurisprudencia — tesis que sostienen la acción (opcional, no bloquea).
      · documento      — la demanda capítulo por capítulo, con los huecos
                         señalados en su lugar y el panel de coherencia.
      · asistente      — chat con DeepSeek para redactar los hechos y completar
                         datos; sus endpoints viven fuera de este formulario.

    Una sola vista para los cinco espacios: la captura ya es intrincada (guarda
    lo válido aunque algo venga mal, calcula, aprueba y finaliza) y duplicarla
    por espacio sería peor que compartirla.

      POST accion=guardar   → guarda y permanece en la página
      POST accion=calcular  → valida y calcula las prestaciones
      POST accion=aprobar   → aprueba los importes para la demanda
      POST accion=finalizar → valida críticos y redirige al editor de demanda
    """
    if not _puede_generar_documentos(request):
        messages.error(request, 'No tienes permiso para generar documentos legales.')
        return redirect('dashboard_asesor')
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)
    if request.method == 'POST':
        expediente = get_object_or_404(get_expedientes_queryset(request.user).select_for_update(), pk=pk)
        expediente.cliente = Cliente.objects.select_for_update().get(pk=expediente.cliente_id)
    cliente = expediente.cliente

    from .hoja_prestaciones import (formularios, validar_formularios, hoja_de,
                                   calcular_hoja, resultado_vigente, huella, empaquetar,
                                   requisitos_para_calcular)
    from .models import HojaPrestaciones
    # Sólo el espacio de Estrategia trae la captura de prestaciones (marca
    # `hoja_calculos`). Un POST de Datos o de Jurisprudencia no la trae:
    # validarla con ese POST la declararía incompleta, bloquearía el guardado y
    # podría borrar el cálculo. En un GET se reconstruye sólo para mostrarla.
    postea_jurisprudencia = 'tesis_present' in request.POST
    if request.method == 'POST':
        constructor = request.POST.get('hoja_calculos') == '1'
    else:
        constructor = bool(hoja_de(expediente))
    hoja_context = formularios(expediente, request.POST if request.method == 'POST' and constructor else None)
    errores = {}
    seccion_abierta = request.GET.get('seccion') or request.POST.get('seccion_abierta') or ''
    espacio = _espacio_de(request.GET.get('espacio') or request.POST.get('espacio'),
                          seccion_abierta)
    # La captura de prestaciones vive en Estrategia: si el POST la trae, el
    # abogado tiene que ver el desglose y los botones de calcular y aprobar.
    # En un GET no se fuerza: pedir «documento» o «jurisprudencia» tiene que
    # respetarse aunque el expediente ya tenga hoja de prestaciones (antes,
    # cualquier expediente con hoja abría siempre Estrategia).
    if request.method == 'POST' and request.POST.get('hoja_calculos') == '1':
        espacio = 'estrategia'

    # Apoderados y autorizados (capítulo 1: proemio).  Viajan en el mismo POST
    # que el acordeón, con sus propios formsets.
    postea_representacion = (
        request.method == 'POST'
        and ('apoderados-TOTAL_FORMS' in request.POST
             or 'autorizados-TOTAL_FORMS' in request.POST)
    )
    representacion_context = formularios_representacion(
        expediente, request.POST if postea_representacion else None
    )

    form_tesis = JurisprudenciaForm(prefix='nueva')

    if request.method == 'POST':
        accion = request.POST.get('accion', 'guardar')

        if postea_representacion:
            apoderados_formset = representacion_context['apoderados_formset']
            autorizados_formset = representacion_context['autorizados_formset']
            if apoderados_formset.is_valid() and autorizados_formset.is_valid():
                apoderados_formset.save()
                autorizados_formset.save()
            else:
                for fs, etiqueta in ((apoderados_formset, 'apoderados'),
                                     (autorizados_formset, 'autorizados')):
                    for formset_errores in fs.errors:
                        for campo, mensajes in formset_errores.items():
                            errores[f'{etiqueta}.{campo}'] = list(mensajes)
                seccion_abierta = seccion_abierta or 'representacion'

        # ─── Jurisprudencia: selección de tesis del expediente ────────
        if postea_jurisprudencia:
            form_tesis, errores_tesis = _guardar_jurisprudencia(
                expediente, request.POST)
            errores.update(errores_tesis)
            if accion == 'guardar' and not errores:
                messages.success(
                    request,
                    '✅ Jurisprudencia guardada. Revisa el apartado en el documento.'
                )
                return redirect(
                    reverse('demanda_asistente', kwargs={'pk': expediente.pk})
                    + '?espacio=jurisprudencia')

        # ─── Validar y guardar los campos del acordeón ────────────────
        form = ClienteForm(request.POST, instance=cliente)
        campos_acordeon = []
        for info in WIZARD_PASOS.values():
            campos_acordeon.extend(info['campos'])

        postea_acordeon = any(c in request.POST for c in campos_acordeon)
        if postea_acordeon:
            errores, datos = _validar_captura_demanda(request.POST, expediente)
            # Se persiste lo válido aunque haya campos con error: antes un solo
            # campo inválido descartaba toda la captura (p. ej. la fecha de
            # nacimiento nunca se guardaba).
            if datos:
                from django.db import transaction
                with transaction.atomic():
                    cliente.save(update_fields=list(datos))
                    expediente.save(update_fields=['tipo_despido'])

        if constructor:
            if accion in ('calcular', 'aprobar', 'finalizar') and not cliente.imss_confirmado:
                errores['imss_confirmado'] = ['Confirma si el trabajador estuvo dado de alta en el IMSS.']
                messages.error(request, errores['imss_confirmado'][0])
            datos_hoja = validar_formularios(expediente, hoja_context, final=accion in ('calcular', 'aprobar'))
            if datos_hoja is None:
                errores['prestaciones'] = ['Revisa los periodos y campos de la hoja de prestaciones.']
            else:
                hoja, _ = HojaPrestaciones.objects.get_or_create(expediente=expediente)
                if hoja.datos != datos_hoja:
                    hoja.datos = datos_hoja
                    hoja.resultado = {}
                    hoja.huella = ''
                    hoja.aprobado_por = None
                    hoja.aprobado_en = None
                    hoja.save()
                if accion == 'calcular' and not errores:
                    try:
                        resultado = calcular_hoja(expediente, datos_hoja)
                        hoja.resultado = empaquetar(resultado)
                        hoja.huella = huella(expediente, datos_hoja)
                        hoja.aprobado_por = None
                        hoja.aprobado_en = None
                        hoja.save()
                        messages.success(request, 'Cálculo listo. Revisa el desglose y aprueba los importes para usarlos en la demanda.')
                    except ValidationError as exc:
                        errores['prestaciones'] = exc.messages
                elif accion == 'aprobar' and not errores:
                    if (resultado_vigente(expediente, hoja) is None
                            or request.POST.get('revision_calculo') != hoja.huella):
                        errores['prestaciones'] = ['Los datos cambiaron o no hay cálculo. Valida y calcula nuevamente antes de aprobar.']
                    else:
                        hoja.aprobado_por = request.user
                        hoja.aprobado_en = timezone.now()
                        hoja.save(update_fields=['aprobado_por', 'aprobado_en'])
                        messages.success(request, 'Importes revisados y aprobados para la demanda.')
                if errores and accion in ('calcular', 'aprobar', 'finalizar'):
                    for mensaje in errores.get('prestaciones', []):
                        messages.error(request, mensaje)
            seccion_abierta = 'prestaciones' if accion in ('calcular', 'aprobar') else seccion_abierta

        if accion == 'siguiente' and not errores and espacio in SIGUIENTE_ESPACIO:
            return redirect(_url_espacio(expediente, SIGUIENTE_ESPACIO[espacio][0]))

        if accion == 'finalizar':
            # Guardar tipo de despido y generar la demanda
            tipo = request.POST.get('tipo_despido', '')
            if tipo in dict(Expediente.TIPO_DESPIDO_CHOICES):
                expediente.tipo_despido = tipo
                expediente.save(update_fields=['tipo_despido'])

            if not errores:
                faltantes = _verificar_datos_criticos(expediente)
                pendiente = _calculo_demanda_pendiente(expediente, calculo_para_demanda(expediente))
                if pendiente:
                    messages.error(request, 'Las prestaciones cambiaron o están pendientes de revisión. Valida, calcula y aprueba los importes en «Estrategia y prestaciones» antes de finalizar.')
                    # Se le deja donde está el trabajo pendiente, no en el documento.
                    seccion_abierta = 'prestaciones'
                elif faltantes:
                    for f in faltantes:
                        messages.error(request, f'Falta: {f["label"]}. Completa el dato para generar la demanda.')
                    seccion_abierta = 'revision'
                else:
                    registrar_movimiento(
                        expediente=expediente,
                        usuario=request.user,
                        accion='actualizacion',
                        detalle='Demanda llenada con el acordeón de demanda'
                    )
                    messages.success(request, '✅ Demanda lista. Revísala capítulo por capítulo y descárgala.')
                    return redirect(_url_espacio(expediente, 'documento'))
            else:
                seccion_abierta = 'revision'
        elif postea_acordeon and not errores:
            if accion not in ('calcular', 'aprobar'):
                messages.success(request, '✅ Datos guardados. Puedes continuar con otra sección.')
                if constructor:
                    return redirect(reverse('demanda_asistente', kwargs={'pk': expediente.pk})
                                    + '?espacio=estrategia&seccion=prestaciones')
        elif postea_acordeon and errores and datos:
            campos = ', '.join(sorted(errores))
            messages.warning(
                request,
                f'✅ Se guardó lo válido, pero estos campos no se aplicaron: {campos}. '
                'Corrígelos para completar la demanda.'
            )
        elif errores:
            messages.error(request, 'Corrige los campos marcados en rojo.')

    # ─── Estado de la demanda: qué falta, dónde impacta y por qué ────
    #
    # Una sola evaluación alimenta los cinco espacios: el conteo del
    # encabezado, el semáforo de cada bloque y los huecos del documento. Antes
    # cada sección decidía su propio color con un solo campo y podía decir
    # «COMPLETA» con la sección vacía.
    from .redaccion import capitulos_html, datos_de_expediente

    datos_motor = datos_de_expediente(expediente)
    calculo_motor = calculo_para_demanda(expediente)
    importes_listos = _calculo_listo(expediente, calculo_motor)
    estado = estado_demanda_mod.estado(expediente, calculo_listo=importes_listos,
                                       datos=datos_motor)

    bloques = {}
    for clave, info in BLOQUES_DEMANDA.items():
        pendiente = estado['por_bloque'].get(
            clave, {'total': 0, 'faltantes': [], 'obligatorios': 0, 'opcionales': 0,
                    'faltantes_obligatorios': [], 'faltantes_opcionales': []})
        bloques[clave] = {
            **info, 'clave': clave,
            'faltantes': pendiente['faltantes'],
            'faltantes_obligatorios': pendiente['faltantes_obligatorios'],
            'faltantes_opcionales': pendiente['faltantes_opcionales'],
            'total_faltantes': pendiente['obligatorios'],
            'total_opcionales': pendiente['opcionales'],
            # Un bloque sólo está completo cuando no le falta NADA obligatorio.
            'completo': pendiente['obligatorios'] == 0,
        }
    # Diccionarios por espacio: el orden de BLOQUES_DEMANDA es el de la pantalla.
    bloques_datos = {clave: b for clave, b in bloques.items() if b['espacio'] == 'datos'}
    bloques_estrategia = {clave: b for clave, b in bloques.items()
                          if b['espacio'] == 'estrategia'}

    # El documento sólo se arma cuando se va a ver: es el trabajo más caro.
    documento = []
    if espacio == 'documento':
        html_capitulos = capitulos_html(
            datos_motor, calculo_motor,
            expediente.tipo_despido or 'injustificado')
        url_de = _url_de_hueco(expediente)
        for clave, partes in DOCUMENTO_BLOQUES:
            html = '\n'.join(html_capitulos[parte] for parte in partes
                             if html_capitulos.get(parte))
            documento.append({
                'clave': clave,
                'info': estado['capitulos'][clave],
                'html': estado_demanda_mod.marcar_html(
                    html, estado['pendientes'], url_de),
                'presente': bool(html),
            })

    bloqueos = [r['etiqueta'] for r in estado['pendientes'] if r['obligatorio']]

    # El espacio del asistente lista los pendientes como atajos al campo que
    # los completa: sale del mismo `estado` que alimenta el semáforo.
    asistente_pendientes = []
    if espacio == 'asistente':
        url_de_pendiente = _url_de_hueco(expediente)
        for requisito in estado['pendientes']:
            asistente_pendientes.append({
                'etiqueta': requisito['etiqueta'],
                'obligatorio': bool(requisito.get('obligatorio')),
                'decision': bool(requisito.get('decision')),
                'ayuda': requisito.get('ayuda') or '',
                'url': url_de_pendiente(requisito),
            })

    # El espacio de jurisprudencia sólo arma su biblioteca cuando se va a ver.
    contexto_jurisprudencia = {}
    if espacio == 'jurisprudencia':
        contexto_jurisprudencia = _contexto_jurisprudencia(expediente, datos_motor)
    tesis_seleccionadas = expediente.tesis_en_demanda.count()

    # Qué falta para poder calcular los importes: la pantalla lo enumera en el
    # mismo bloque, en lugar de mandar al abogado a buscarlo entre 130 campos.
    requisitos_calculo = requisitos_para_calcular(expediente, hoja_context)
    calculo_listo_captura = all(r['cumplido'] for r in requisitos_calculo)

    # Cuántos pendientes OBLIGATORIOS se capturan en cada espacio: es lo que
    # marca las pestañas (un dato opcional no puede poner en rojo la pestaña).
    pendientes_por_espacio = {}
    for requisito in estado['pendientes']:
        if not requisito.get('obligatorio'):
            continue
        pendientes_por_espacio[requisito['espacio']] = (
            pendientes_por_espacio.get(requisito['espacio'], 0) + 1)
    titulo_espacio = dict((clave, titulo) for clave, titulo, _ in
                          estado_demanda_mod.ESPACIOS)[espacio]

    form = ClienteForm(instance=cliente)
    hoja = hoja_de(expediente)
    calculo = resultado_vigente(expediente, hoja) if hoja else None
    hoja_context['hoja'] = hoja
    faltantes_criticos = _verificar_datos_criticos(expediente)
    advertencias_accion = advertencias_accion_cliente(cliente)

    return render(request, 'expedientes/demanda_asistente.html', {
        **hoja_context,
        **representacion_context,
        **contexto_jurisprudencia,
        'form_tesis': form_tesis,
        'tesis_seleccionadas': tesis_seleccionadas,
        'calculo_aprobado': bool(resultado_vigente(expediente, hoja, aprobado=True)),
        'expediente': expediente,
        'cliente': cliente,
        'form': form,
        'pasos_info': WIZARD_PASOS,
        'pasos_keys': list(WIZARD_PASOS.keys()),
        'errores': errores,
        'seccion_abierta': (seccion_abierta if seccion_abierta in WIZARD_PASOS
                            or seccion_abierta in ('revision', 'prestaciones',
                                                   'representacion', 'imss',
                                                   'jurisprudencia')
                            else ''),
        'tipos_despido': Expediente.TIPO_DESPIDO_CHOICES,
        'calculo': calculo,
        'faltantes_criticos': faltantes_criticos,
        'advertencias_accion': advertencias_accion,
        'ESTADO_COLORS': ESTADO_COLORS,
        # ─── Espacio de trabajo de la demanda ───
        'espacio': espacio,
        'espacios': estado_demanda_mod.ESPACIOS,
        'siguiente_espacio': SIGUIENTE_ESPACIO.get(espacio),
        'estado_demanda': estado,
        'bloques_datos': bloques_datos,
        'bloques_estrategia': bloques_estrategia,
        'documento': documento,
        'bloqueos': bloqueos,
        'importes_listos': importes_listos,
        'puede_descargar': not bloqueos,
        'pendientes_por_espacio': pendientes_por_espacio,
        'titulo_espacio': titulo_espacio,
        'requisitos_calculo': requisitos_calculo,
        'calculo_listo_captura': calculo_listo_captura,
        'asistente_disponible': asistente_ia_mod.disponible(),
        'asistente_modelo': asistente_ia_mod.modelo(),
        'asistente_pendientes': asistente_pendientes,
    })


@login_required
def captura_voz(request, pk):
    """Asistente de captura por voz del expediente.

    La pantalla pregunta, uno a uno, los datos que la demanda necesita; el
    dictado se interpreta en el navegador contra `captura_voz_interpretar` y al
    final se guarda por la MISMA validación del acordeón
    (`_validar_captura_demanda`), no por una ruta paralela.

    GET  → la pantalla con el guion y lo ya capturado.
    POST → guarda lo capturado y devuelve JSON con el destino.
    """
    if not _puede_generar_documentos(request):
        messages.error(request, 'No tienes permiso para capturar la demanda.')
        return redirect('dashboard_asesor')
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)
    cliente = expediente.cliente

    if request.method == 'POST':
        tipo_original = expediente.tipo_despido
        errores, datos = _validar_captura_demanda(request.POST, expediente)
        # La captura por voz no elige el tipo de separación: no puede cambiarlo.
        expediente.tipo_despido = tipo_original
        if datos:
            with transaction.atomic():
                cliente.save(update_fields=list(datos))
        if errores:
            return JsonResponse({'guardado': False, 'errores': errores}, status=400)
        messages.success(
            request,
            '✅ Datos capturados por voz. Revisa lo que falta en el espacio Datos.'
        )
        return JsonResponse({
            'guardado': True,
            'redirect': (reverse('demanda_asistente', kwargs={'pk': expediente.pk})
                         + '?espacio=datos'),
        })

    from .captura_voz import pasos_con_valores
    from .transcripcion import disponible as transcripcion_disponible
    pasos = pasos_con_valores(cliente)
    return render(request, 'expedientes/captura_voz.html', {
        'expediente': expediente,
        'cliente': cliente,
        'pasos': pasos,
        'faltantes': sum(1 for paso in pasos if not paso['capturado']),
        'config_voz': {
            'servidor': transcripcion_disponible(),
            'transcribir_url': reverse('captura_voz_transcribir',
                                       kwargs={'pk': expediente.pk}),
        },
    })


@login_required
@require_POST
def captura_voz_interpretar(request, pk):
    """Interpreta un dictado: «3 de mayo de 2022» → fecha ISO, etc."""
    if not _puede_generar_documentos(request):
        return JsonResponse({'error': 'No autorizado'}, status=403)
    get_object_or_404(get_expedientes_queryset(request.user), pk=pk)
    try:
        carga = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Solicitud inválida.'}, status=400)
    from .captura_voz import interpretar
    return JsonResponse(interpretar(carga.get('campo', ''), carga.get('texto', '')))


@login_required
@require_POST
def captura_voz_transcribir(request, pk):
    """Transcribe en el servidor el audio del dictado (sin servicios externos).

    El audio no se guarda: se escribe en un temporal, se transcribe y se borra.
    Devuelve `{'texto': ...}`; si no se entendió, el texto viene vacío y con un
    mensaje para la pantalla.
    """
    if not _puede_generar_documentos(request):
        return JsonResponse({'error': 'No autorizado'}, status=403)
    get_object_or_404(get_expedientes_queryset(request.user), pk=pk)

    archivo = request.FILES.get('audio')
    if archivo is None:
        return JsonResponse({'error': 'No se recibió audio.'}, status=400)
    if archivo.size > settings.MAX_AUDIO_DICTADO_BYTES:
        return JsonResponse(
            {'error': 'El audio es demasiado largo. Graba menos de un minuto.'},
            status=400)

    from .transcripcion import disponible, transcribir_audio
    if not disponible():
        return JsonResponse(
            {'error': 'La transcripción en el servidor no está disponible en '
                      'esta instalación.'},
            status=503)
    try:
        texto = (transcribir_audio(archivo) or '').strip()
    except Exception:
        logger.exception('Error transcribiendo dictado del expediente %s', pk)
        return JsonResponse(
            {'error': 'No se pudo transcribir el audio. Intenta de nuevo o '
                      'escribe el dato.'},
            status=500)
    return JsonResponse({
        'texto': texto,
        'error': '' if texto else
        'No se entendió el audio. Intenta de nuevo o escribe el dato.',
    })


# ─── Asistente de demandas (DeepSeek) ───────────────────────────────────────

def _cuota_asistente_disponible(user) -> bool:
    """Tope de consultas por usuario y por hora.

    Protege la cuenta del despacho de un bucle del navegador o de un uso
    accidental intensivo. `DEEPSEEK_MAX_CONSULTAS_HORA=0` lo desactiva.
    """
    try:
        limite = int(getattr(settings, 'DEEPSEEK_MAX_CONSULTAS_HORA', 40) or 0)
    except (TypeError, ValueError):
        limite = 40
    if limite <= 0:
        return True
    clave = f'asistente-ia:{user.pk}:{timezone.now():%Y%m%d%H}'
    usos = cache.get(clave, 0)
    if usos >= limite:
        return False
    cache.set(clave, usos + 1, 3600)
    return True


@login_required
@require_POST
def demanda_asistente_ia_mensaje(request, pk):
    """Una consulta al asistente, con el contexto del expediente.

    Devuelve JSON: respuesta, preguntas, propuestas y borrador de hechos. Nada
    de lo que devuelve se guarda: el abogado aplica lo que apruebe desde la
    pantalla (`demanda_asistente_ia_aplicar`).
    """
    if not _puede_generar_documentos(request):
        return JsonResponse(
            {'error': 'No tienes permiso para generar documentos legales.'},
            status=403)
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)

    if not asistente_ia_mod.disponible():
        return JsonResponse({
            'error': 'El asistente no está configurado. Agrega DEEPSEEK_API_KEY '
                     'en el entorno del servidor.',
        }, status=503)

    try:
        carga = json.loads(request.body or '{}')
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'error': 'Solicitud inválida.'}, status=400)
    if not isinstance(carga, dict):
        return JsonResponse({'error': 'Solicitud inválida.'}, status=400)

    mensaje = str(carga.get('mensaje') or '').strip()
    if not mensaje:
        return JsonResponse({'error': 'Escribe una consulta para el asistente.'}, status=400)
    if len(mensaje) > 4000:
        return JsonResponse(
            {'error': 'La consulta es demasiado larga (máximo 4000 caracteres).'},
            status=400)

    if not _cuota_asistente_disponible(request.user):
        return JsonResponse({
            'error': 'Llegaste al límite de consultas por hora. Intenta más tarde.',
        }, status=429)

    from .redaccion import datos_de_expediente

    datos_motor = datos_de_expediente(expediente)
    calculo = calculo_para_demanda(expediente)
    calculo_listo = _calculo_listo(expediente, calculo)
    estado = estado_demanda_mod.estado(
        expediente, calculo_listo=calculo_listo, datos=datos_motor)

    try:
        resultado = asistente_ia_mod.responder(
            expediente, mensaje,
            historial=carga.get('historial') or [],
            estado=estado, calculo_listo=calculo_listo)
    except asistente_ia_mod.AsistenteNoConfigurado:
        return JsonResponse({'error': 'El asistente no está configurado.'}, status=503)
    except asistente_ia_mod.AsistenteError as exc:
        return JsonResponse({'error': exc.mensaje}, status=502)
    return JsonResponse(resultado)


@login_required
@require_POST
@transaction.atomic
def demanda_asistente_ia_aplicar(request, pk):
    """Aplica las propuestas que el abogado aprobó.

    Vuelve a validar cada valor con `asistente_ia.normalizar_valor` y guarda por
    la MISMA ruta que la captura manual (`_validar_captura_demanda`): reglas,
    unicidad de CURP y fechas coherentes se comprueban igual.
    """
    if not _puede_generar_documentos(request):
        return JsonResponse(
            {'error': 'No tienes permiso para modificar la demanda.'}, status=403)
    expediente = get_object_or_404(
        get_expedientes_queryset(request.user).select_for_update(), pk=pk)
    expediente.cliente = Cliente.objects.select_for_update().get(
        pk=expediente.cliente_id)

    try:
        carga = json.loads(request.body or '{}')
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'error': 'Solicitud inválida.'}, status=400)
    if not isinstance(carga, dict):
        return JsonResponse({'error': 'Solicitud inválida.'}, status=400)

    propuestas = carga.get('propuestas')
    if not isinstance(propuestas, list) or not propuestas:
        return JsonResponse({'error': 'No hay propuestas que aplicar.'}, status=400)

    campos, descripcion, aplicadas, descartadas = {}, None, [], []
    for propuesta in propuestas[:12]:
        if not isinstance(propuesta, dict):
            continue
        campo = str(propuesta.get('campo') or '')
        if campo not in asistente_ia_mod.CAMPOS_APLICABLES:
            descartadas.append({'campo': campo, 'motivo': 'campo no permitido'})
            continue
        valor, motivo = asistente_ia_mod.normalizar_valor(campo, propuesta.get('valor'))
        if motivo:
            descartadas.append({'campo': campo, 'etiqueta': asistente_ia_mod.CAMPOS[campo]['etiqueta'],
                                'motivo': motivo})
            continue
        if campo == 'descripcion_hechos':
            descripcion = valor
        else:
            campos[campo] = valor

    errores = {}
    if campos:
        errores, validados = _validar_captura_demanda(campos, expediente)
        # `_validar_captura_demanda` recorre también los booleanos del acordeón
        # (los checkboxes apagados no viajan en el POST). Aquí sólo se guarda lo
        # que el abogado aprobó: aplicar «puesto» no puede desmarcar «hubo
        # documento de despido».
        datos = {campo: valor for campo, valor in validados.items()
                 if campo in campos}
        if datos:
            cliente = expediente.cliente
            cliente.save(update_fields=list(datos))
            expediente.save(update_fields=['tipo_despido'])
            aplicadas.extend(sorted(datos))

    if descripcion is not None:
        expediente.cliente.descripcion_hechos = descripcion
        expediente.cliente.save(update_fields=['descripcion_hechos'])
        aplicadas.append('descripcion_hechos')

    if aplicadas:
        messages.success(
            request,
            '✅ Propuestas aplicadas: ' + ', '.join(aplicadas) + '. Revísalas en el expediente.')
    return JsonResponse({
        'aplicadas': aplicadas,
        'errores': errores,
        'descartadas': descartadas,
    })


@login_required
@require_POST
def copiar_representacion(request, pk):
    """Copia apoderados y autorizados del expediente anterior que los tenga.

    En un despacho los apoderados son siempre los mismos, así que se precargan
    del caso previo para no teclearlos en cada demanda.  No sobreescribe: sólo
    agrega los que falten por nombre.
    """
    if not _puede_generar_documentos(request):
        messages.error(request, 'No tienes permiso para editar la representación.')
        return redirect('dashboard_asesor')
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)

    apoderados, autorizados = apoderados_de_referencia(expediente)
    if not apoderados and not autorizados:
        messages.warning(
            request,
            'No hay un expediente anterior con apoderados capturados para copiar. '
            'Captúralos una vez y los siguientes casos podrán reutilizarlos.'
        )
        return redirect(reverse('demanda_asistente', kwargs={'pk': expediente.pk})
                        + '?seccion=representacion')

    existentes_ap = set(expediente.apoderados.values_list('nombre', flat=True))
    existentes_aut = set(expediente.autorizados.values_list('nombre', flat=True))
    orden_ap = expediente.apoderados.count()
    orden_aut = expediente.autorizados.count()

    nuevos_ap = nuevos_aut = 0
    for apoderado in apoderados:
        if apoderado.nombre in existentes_ap:
            continue
        orden_ap += 1
        ApoderadoLegal.objects.create(
            expediente=expediente,
            nombre=apoderado.nombre,
            cedula_profesional=apoderado.cedula_profesional,
            orden=orden_ap,
        )
        nuevos_ap += 1
    for autorizado in autorizados:
        if autorizado.nombre in existentes_aut:
            continue
        orden_aut += 1
        AutorizadoNotificacion.objects.create(
            expediente=expediente,
            nombre=autorizado.nombre,
            orden=orden_aut,
        )
        nuevos_aut += 1

    if nuevos_ap or nuevos_aut:
        messages.success(
            request,
            f'✅ Se copiaron {nuevos_ap} apoderado(s) y {nuevos_aut} '
            f'autorizado(s) del expediente anterior. Revisa el proemio antes de descargar.'
        )
    else:
        messages.info(request, 'Los apoderados del expediente anterior ya estaban capturados.')

    return redirect(reverse('demanda_asistente', kwargs={'pk': expediente.pk})
                    + '?seccion=representacion')


@login_required
def demanda_guardar_machote(request, pk):
    """
    Guarda el contenido actual del editor como machote reutilizable.
    Convierte los datos específicos del cliente en marcadores {{ variable }}.
    """
    if not _puede_generar_documentos(request):
        messages.error(request, 'No tienes permiso para guardar machotes.')
        return redirect('dashboard_asesor')
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)

    if request.method != 'POST':
        return redirect('demanda_editor', pk=expediente.pk)

    contenido_html = request.POST.get('contenido', '')
    nombre = (request.POST.get('nombre', '') or '').strip()[:200]
    if not contenido_html or not nombre:
        messages.error(request, 'Nombre y contenido son obligatorios para guardar el machote.')
        return redirect('demanda_editor', pk=expediente.pk)

    # Evitar duplicados: si ya existe un machote con ese nombre, avisar
    if Machote.objects.filter(nombre__iexact=nombre).exists():
        messages.warning(
            request,
            f'⚠️ Ya existe un machote llamado "{nombre}". Usa otro nombre para no sobrescribirlo.'
        )
        return redirect('demanda_editor', pk=expediente.pk)

    try:
        from .management.commands.importar_machotes import reemplazar_datos_con_marcadores

        cliente = expediente.cliente
        html_con_marcadores = reemplazar_datos_con_marcadores(contenido_html)

        # Reemplazar también el nombre del cliente y de la empresa (datos
        # específicos del caso que la plantilla debe reutilizar)
        sustituciones_extra = []
        if cliente.nombre:
            sustituciones_extra.append((cliente.nombre, '{{ nombre_cliente }}'))
        if cliente.empresa_razon_social or cliente.empresa:
            sustituciones_extra.append(
                (cliente.empresa_razon_social or cliente.empresa, '{{ nombre_empresa }}')
            )
        if cliente.puesto:
            sustituciones_extra.append((cliente.puesto, '{{ puesto_trabajador }}'))
        if cliente.direccion_completa:
            sustituciones_extra.append((cliente.direccion_completa, '{{ direccion_cliente }}'))

        for texto, marcador in sustituciones_extra:
            if not texto:
                continue
            patron = re.compile(r'\b' + re.escape(texto.strip()) + r'\b', re.IGNORECASE)
            html_con_marcadores = patron.sub(marcador, html_con_marcadores)

        machote = Machote.objects.create(
            nombre=nombre,
            descripcion=f'Guardado desde el editor de demanda del expediente {expediente.numero} ({expediente.cliente.nombre})',
            categoria='demanda',
            tipo_despido=expediente.tipo_despido or None,
            jurisdiccion='federal',
            contenido_html=html_con_marcadores,
            icono='📝',
            activo=True,
        )

        registrar_movimiento(
            expediente=expediente,
            usuario=request.user,
            accion='actualizacion',
            detalle=f'Machote guardado desde el editor: {machote.nombre}'
        )
        messages.success(
            request,
            f'✅ Machote "{machote.nombre}" guardado en la librería. '
            'Los datos del cliente se reemplazaron por marcadores {{ }} reutilizables.'
        )
    except Exception as e:
        logger.exception('Error guardando machote desde editor para expediente %s', expediente.numero)
        messages.error(request, 'Error al guardar el machote. Intenta de nuevo.')

    return redirect('demanda_editor', pk=expediente.pk)


@login_required
def demanda_descargar(request, pk):
    """Descarga del editor Quill retirado. La demanda se descarga desde el
    espacio Documento (`demanda_capitulos_descargar`), que sí bloquea huecos."""
    if not _puede_generar_documentos(request):
        messages.error(request, 'No tienes permiso para descargar documentos legales.')
        return redirect('dashboard_asesor')
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)
    return redirect(_url_espacio(expediente, 'documento'))


@login_required
def demanda_capitulos_descargar(request, pk):
    """Descarga la demanda con el formato de CAPÍTULOS del estándar del despacho.

    A diferencia del editor Quill, esta salida se arma completa desde los datos
    del expediente (proemio, demandados, prestaciones, anexo de jornada, hechos,
    pruebas y derecho) sin pasar por el editor, que es lo que el abogado puede
    mandar directo a la plataforma del Tribunal.

    Ver docs/referencia/demanda_injustificado_estandar.pdf
    """
    if not _puede_generar_documentos(request):
        messages.error(request, 'No tienes permiso para descargar documentos legales.')
        return redirect('dashboard_asesor')
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)

    from .hoja_prestaciones import hoja_de, resultado_vigente
    if hoja_de(expediente) and resultado_vigente(expediente, aprobado=True) is None:
        messages.error(
            request,
            'Valida, calcula y aprueba las prestaciones vigentes antes de generar '
            'la demanda.'
        )
        return redirect(reverse('demanda_asistente', kwargs={'pk': expediente.pk})
                        + '?espacio=estrategia&seccion=prestaciones')

    # El escrito que se presenta no puede salir con huecos ni con datos que el
    # motor sustituye en silencio. La lista sale del MISMO estado que muestra
    # la pantalla del documento: lo que el abogado ve es lo que le bloquea.
    faltantes = estado_demanda_mod.bloqueos(
        expediente, calculo_listo=_calculo_listo(expediente))
    if faltantes:
        for etiqueta in faltantes:
            messages.error(request, f'⚠️ No se puede descargar: falta {etiqueta}.')
        return redirect(reverse('demanda_asistente', kwargs={'pk': expediente.pk})
                        + '?espacio=documento')

    try:
        from .redaccion import generar_demanda_capitulos_docx

        doc = generar_demanda_capitulos_docx(expediente)
        response = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.'
                         'wordprocessingml.document'
        )
        nombre_cliente = re.sub(r'[^\w\-]', '_', expediente.cliente.nombre)
        response['Content-Disposition'] = (
            f'attachment; filename="Demanda_{expediente.numero}_{nombre_cliente}.docx"'
        )
        doc.save(response)

        registrar_movimiento(
            expediente=expediente,
            usuario=request.user,
            accion='actualizacion',
            detalle='Demanda generada por capítulos (proemio, prestaciones, '
                    'hechos, pruebas y derecho)'
        )
        return response

    except Exception:
        logger.exception('Error generando la demanda por capítulos del expediente %s',
                         expediente.numero)
        messages.error(request, 'Error al generar la demanda. Intenta de nuevo.')
        return redirect('demanda_asistente', pk=expediente.pk)


@login_required
def generar_demanda(request, pk):
    """
    Genera y descarga un documento Word de Demanda Laboral
    con los datos del expediente y cálculos integrados.
    (Versión directa sin edición)
    """
    if not _puede_generar_documentos(request):
        messages.error(request, 'No tienes permiso para generar documentos legales.')
        return redirect('dashboard_asesor')
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)
    from .hoja_prestaciones import hoja_de, resultado_vigente
    if hoja_de(expediente) and resultado_vigente(expediente, aprobado=True) is None:
        messages.error(request, 'Valida, calcula y aprueba las prestaciones vigentes antes de generar o descargar la demanda.')
        return redirect('demanda_asistente', pk=expediente.pk)


    try:
        doc = generar_demanda_word(expediente)

        # Preparar respuesta
        response = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document'
        )
        nombre_archivo = f"Demanda_{expediente.numero}_{re.sub(r'[^\w\-]', '_', expediente.cliente.nombre)}.docx"
        response['Content-Disposition'] = f'attachment; filename="{nombre_archivo}"'

        doc.save(response)

        registrar_movimiento(
            expediente=expediente,
            usuario=request.user,
            accion='actualizacion',
            detalle='Documento de demanda laboral generado y descargado'
        )

        return response

    except Exception as e:
        logger.exception("Error generando demanda para expediente %s", expediente.numero)
        messages.error(request, 'Error al generar la demanda. Intenta de nuevo o contacta al administrador.')
        return redirect('expediente_detail', pk=expediente.pk)


# ─── Transferencias de Casos ────────────────────────────────────────────

def _notificar_transferencia(solicitud, asesor_anterior, nuevo_asesor, admin_user, comentario=''):
    """
    Envía notificaciones por email al asesor anterior y al nuevo asesor
    cuando una transferencia es aprobada.
    """
    expediente = solicitud.expediente
    cliente = expediente.cliente

    asesor_anterior_nombre = asesor_anterior.get_full_name() or asesor_anterior.username
    nuevo_asesor_nombre = nuevo_asesor.get_full_name() or nuevo_asesor.username
    admin_nombre = admin_user.get_full_name() or admin_user.username

    # ─── Email al asesor anterior (se le fue aprobada la transferencia) ───
    asunto_anterior = f'✅ Transferencia aprobada — {expediente.numero} ({cliente.nombre})'
    mensaje_anterior = f"""
Hola {asesor_anterior_nombre},

Tu solicitud de transferencia para el caso {expediente.numero} ha sido APROBADA.

📋 Caso: {expediente.numero} — {cliente.nombre}
🔄 Asignado a: {nuevo_asesor_nombre}
📝 Motivo: {solicitud.motivo}
✅ Aprobado por: {admin_nombre}
"""
    if comentario:
        mensaje_anterior += f"\n💬 Comentario: {comentario}"
    mensaje_anterior += f"""

El caso ya no aparece en tu bandeja. El nuevo asesor se encargará del seguimiento.

Saludos,
Sistema de Gestión de Conciliacion Laboral Tijuana
"""

    # ─── Email al nuevo asesor (se le asignó un nuevo caso) ───
    asunto_nuevo = f'📋 Nuevo caso asignado — {expediente.numero} ({cliente.nombre})'
    mensaje_nuevo = f"""
Hola {nuevo_asesor_nombre},

Se te ha asignado un nuevo caso.

📋 Caso: {expediente.numero} — {cliente.nombre}
📌 Estado: {expediente.get_estado_display()}
👤 Asesor anterior: {asesor_anterior_nombre}
📝 Motivo de transferencia: {solicitud.motivo}
"""
    if comentario:
        mensaje_nuevo += f"💬 Comentario: {comentario}\n"
    mensaje_nuevo += f"""

Por favor revisa el expediente para dar continuidad al caso.

Saludos,
Sistema de Gestión de Conciliacion Laboral Tijuana
"""

    # Enviar emails
    fallos = []

    if asesor_anterior.email:
        try:
            send_mail(
                subject=asunto_anterior,
                message=mensaje_anterior,
                from_email=None,  # usa DEFAULT_FROM_EMAIL
                recipient_list=[asesor_anterior.email],
                fail_silently=False,
            )
        except Exception as e:
            logger.warning(f"Error enviando notificación a {asesor_anterior.email}: {e}")
            fallos.append(asesor_anterior.email)
    else:
        fallos.append(f"{asesor_anterior_nombre} (sin email)")

    if nuevo_asesor.email:
        try:
            send_mail(
                subject=asunto_nuevo,
                message=mensaje_nuevo,
                from_email=None,
                recipient_list=[nuevo_asesor.email],
                fail_silently=False,
            )
        except Exception as e:
            logger.warning(f"Error enviando notificación a {nuevo_asesor.email}: {e}")
            fallos.append(nuevo_asesor.email)
    else:
        fallos.append(f"{nuevo_asesor_nombre} (sin email)")

    return fallos


@login_required
def solicitar_transferencia(request, pk):
    """
    Muestra el formulario para solicitar la transferencia de un expediente.
    Solo el asesor asignado puede solicitar la transferencia.
    """
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)

    # Validar que solo el asesor asignado pueda solicitar transferencia
    if request.user != expediente.asesor:
        messages.error(request, 'Solo el asesor asignado al caso puede solicitar una transferencia.')
        return redirect('expediente_detail', pk=expediente.pk)

    # Validar que no tenga una solicitud pendiente
    if expediente.solicitudes_transferencia.filter(estado='pendiente').exists():
        messages.warning(request, 'Ya existe una solicitud de transferencia pendiente para este expediente.')
        return redirect('expediente_detail', pk=expediente.pk)

    asesores_disponibles = User.objects.filter(
        profile__rol='asesor',
        is_active=True
    ).exclude(pk=request.user.pk).order_by('first_name')

    return render(request, 'expedientes/transferencia_form.html', {
        'expediente': expediente,
        'asesores_disponibles': asesores_disponibles,
        'ESTADO_COLORS': ESTADO_COLORS,
    })


@login_required
def enviar_solicitud_transferencia(request, pk):
    """
    Procesa el formulario de solicitud de transferencia.
    """
    if request.method != 'POST':
        return redirect('solicitar_transferencia', pk=pk)

    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)

    if request.user != expediente.asesor:
        messages.error(request, 'No autorizado.')
        return redirect('expediente_detail', pk=expediente.pk)

    motivo = request.POST.get('motivo', '').strip()
    asesor_destino_id = request.POST.get('asesor_destino')

    if not motivo:
        messages.error(request, 'Debes explicar el motivo de la transferencia.')
        return redirect('solicitar_transferencia', pk=expediente.pk)

    asesor_destino = None
    if asesor_destino_id:
        try:
            asesor_destino = User.objects.get(
                pk=asesor_destino_id,
                profile__rol='asesor',
                is_active=True
            )
        except User.DoesNotExist:
            messages.warning(request, 'El asesor seleccionado no está disponible. La solicitud quedará abierta para que administración asigne.')

    SolicitudTransferencia.objects.create(
        expediente=expediente,
        solicitante=request.user,
        asesor_destino=asesor_destino,
        motivo=motivo,
    )

    registrar_movimiento(
        expediente=expediente,
        usuario=request.user,
        accion='actualizacion',
        detalle=f'Solicitud de transferencia enviada. Motivo: {motivo[:100]}'
    )

    messages.success(request, '✅ Solicitud de transferencia enviada. El área administrativa revisará y asignará un nuevo asesor.')
    return redirect('expediente_detail', pk=expediente.pk)


@login_required
def gestionar_transferencias(request):
    """
    Panel de gestión de transferencias para administradores.
    Muestra todas las solicitudes pendientes y el historial reciente.
    """
    if not hasattr(request.user, 'profile') or request.user.profile.rol not in ['admin', 'superadmin']:
        messages.error(request, 'No tienes permisos para gestionar transferencias.')
        return redirect('dashboard_asesor')

    pendientes = SolicitudTransferencia.objects.filter(
        estado='pendiente'
    ).select_related(
        'expediente', 'expediente__cliente',
        'solicitante', 'asesor_destino'
    ).order_by('-created_at')

    historial = SolicitudTransferencia.objects.exclude(
        estado='pendiente'
    ).select_related(
        'expediente', 'expediente__cliente',
        'solicitante', 'resuelto_por', 'asesor_asignado'
    ).order_by('-fecha_resolucion')[:20]

    asesores_disponibles = User.objects.filter(
        profile__rol='asesor',
        is_active=True
    ).order_by('first_name')

    return render(request, 'expedientes/transferencias_gestion.html', {
        'pendientes': pendientes,
        'historial': historial,
        'asesores_disponibles': asesores_disponibles,
        'ESTADO_COLORS': ESTADO_COLORS,
    })


@login_required
def aprobar_transferencia(request, pk):
    """
    Admin aprueba la transferencia y reasigna el expediente a un nuevo asesor.
    """
    if not hasattr(request.user, 'profile') or request.user.profile.rol not in ['admin', 'superadmin']:
        messages.error(request, 'No tienes permisos para aprobar transferencias.')
        return redirect('dashboard_asesor')

    solicitud = get_object_or_404(SolicitudTransferencia, pk=pk, estado='pendiente')
    expediente = solicitud.expediente

    if request.method == 'POST':
        nuevo_asesor_id = request.POST.get('nuevo_asesor')
        comentario = request.POST.get('comentario', '').strip()

        if not nuevo_asesor_id:
            messages.error(request, 'Debes seleccionar un asesor para reasignar el caso.')
            return redirect('gestionar_transferencias')

        try:
            nuevo_asesor = User.objects.get(
                pk=nuevo_asesor_id,
                profile__rol='asesor',
                is_active=True
            )
        except User.DoesNotExist:
            messages.error(request, 'El asesor seleccionado no es válido.')
            return redirect('gestionar_transferencias')

        # Reasignar el expediente
        asesor_anterior = expediente.asesor
        expediente.asesor = nuevo_asesor
        expediente.save()

        # Marcar solicitud como aprobada
        solicitud.estado = 'aprobada'
        solicitud.resuelto_por = request.user
        solicitud.asesor_asignado = nuevo_asesor
        solicitud.comentario_admin = comentario
        solicitud.fecha_resolucion = timezone.now()
        solicitud.save()

        registrar_movimiento(
            expediente=expediente,
            usuario=request.user,
            accion='actualizacion',
            detalle=(f'Expediente transferido de {asesor_anterior.get_full_name() or asesor_anterior.username} '
                     f'a {nuevo_asesor.get_full_name() or nuevo_asesor.username}. '
                     f'Motivo: {solicitud.motivo[:100]}')
        )

        # Notificar a los asesores por email
        fallos = _notificar_transferencia(
            solicitud=solicitud,
            asesor_anterior=asesor_anterior,
            nuevo_asesor=nuevo_asesor,
            admin_user=request.user,
            comentario=comentario,
        )

        # Crear notificaciones internas
        enlace = reverse('expediente_detail', kwargs={'pk': expediente.pk})

        _crear_notificacion(
            usuario=asesor_anterior,
            titulo=f'✅ Transferencia aprobada — {expediente.numero}',
            mensaje=f'Tu solicitud de transferencia para {expediente.cliente.nombre} fue aprobada. '
                    f'El caso fue reasignado a {nuevo_asesor.get_full_name() or nuevo_asesor.username}.',
            tipo='transferencia',
            link=enlace,
        )
        _crear_notificacion(
            usuario=nuevo_asesor,
            titulo=f'📋 Nuevo caso asignado — {expediente.numero}',
            mensaje=f'Se te ha asignado el caso de {expediente.cliente.nombre}. '
                    f'Asesor anterior: {asesor_anterior.get_full_name() or asesor_anterior.username}.',
            tipo='transferencia',
            link=enlace,
        )

        msg = f'✅ Transferencia aprobada. Caso {expediente.numero} reasignado a {nuevo_asesor.get_full_name() or nuevo_asesor.username}.'
        if fallos:
            msg += f' ⚠️ No se pudo notificar a: {", ".join(fallos)}'
        messages.success(request, msg)
        return redirect('gestionar_transferencias')

    return redirect('gestionar_transferencias')


@login_required
def rechazar_transferencia(request, pk):
    """
    Admin rechaza la solicitud de transferencia.
    """
    if not hasattr(request.user, 'profile') or request.user.profile.rol not in ['admin', 'superadmin']:
        messages.error(request, 'No tienes permisos para rechazar transferencias.')
        return redirect('dashboard_asesor')

    solicitud = get_object_or_404(SolicitudTransferencia, pk=pk, estado='pendiente')
    expediente = solicitud.expediente

    if request.method == 'POST':
        comentario = request.POST.get('comentario', '').strip()

        solicitud.estado = 'rechazada'
        solicitud.resuelto_por = request.user
        solicitud.comentario_admin = comentario
        solicitud.fecha_resolucion = timezone.now()
        solicitud.save()

        registrar_movimiento(
            expediente=expediente,
            usuario=request.user,
            accion='actualizacion',
            detalle=f'Solicitud de transferencia rechazada. Motivo: {comentario or "Sin comentario"}'
        )

        # Notificar al solicitante que su transferencia fue rechazada
        _crear_notificacion(
            usuario=solicitud.solicitante,
            titulo=f'❌ Transferencia rechazada — {expediente.numero}',
            mensaje=f'Tu solicitud de transferencia para {expediente.cliente.nombre} fue rechazada. '
                    f'Comentario: {comentario or "Sin comentario"}.',
            tipo='transferencia',
            link=reverse('expediente_detail', kwargs={'pk': expediente.pk}),
        )

        messages.warning(request, f'Solicitud de transferencia rechazada para el caso {expediente.numero}.')
        return redirect('gestionar_transferencias')

    return redirect('gestionar_transferencias')


@login_required
def cancelar_transferencia(request, pk):
    """
    El asesor cancela su propia solicitud de transferencia (si aún está pendiente).
    """
    solicitud = get_object_or_404(
        SolicitudTransferencia,
        pk=pk,
        solicitante=request.user,
        estado='pendiente'
    )
    expediente = solicitud.expediente

    if request.method == 'POST':
        solicitud.estado = 'cancelada'
        solicitud.fecha_resolucion = timezone.now()
        solicitud.save()

        registrar_movimiento(
            expediente=expediente,
            usuario=request.user,
            accion='actualizacion',
            detalle='Solicitud de transferencia cancelada por el solicitante.'
        )

        messages.info(request, 'Solicitud de transferencia cancelada.')
        return redirect('expediente_detail', pk=expediente.pk)

    return redirect('expediente_detail', pk=expediente.pk)


# ─── Notificaciones ──────────────────────────────────────────────────

@login_required
@require_POST
def marcar_notificacion_leida(request, pk):
    """Marca una notificación como leída."""
    noti = get_object_or_404(Notificacion, pk=pk, usuario=request.user)
    noti.leida = True
    noti.save()
    return JsonResponse({'success': True})


@login_required
@require_POST
def marcar_todas_leidas(request):
    """Marca todas las notificaciones del usuario como leídas."""
    count = Notificacion.objects.filter(usuario=request.user, leida=False).update(leida=True)
    return JsonResponse({'success': True, 'count': count})


def _crear_notificacion(usuario, titulo, mensaje='', tipo='sistema', link=''):
    """Helper para crear una notificación."""
    return Notificacion.objects.create(
        usuario=usuario,
        titulo=titulo,
        mensaje=mensaje,
        tipo=tipo,
        link=link,
    )


# ─── Toggle favorito machote ───────────────────────────────────────────

@login_required
@require_POST
def toggle_machote_favorito(request, machote_id):
    """
    Marca/desmarca un machote como favorito.
    Los favoritos aparecen primero en el editor de demanda.
    """
    machote = get_object_or_404(Machote, pk=machote_id, activo=True)
    machote.favorito = not machote.favorito
    machote.save(update_fields=['favorito'])

    return JsonResponse({
        'success': True,
        'favorito': machote.favorito,
        'machote_id': machote.pk,
    })


# ─── Machotes / Generador de Documentos ────────────────────────────────


@login_required
def machotes_listar(request, pk):
    """
    Lista los machotes disponibles para un expediente.
    Filtra por tipo de despido si el expediente tiene uno asignado.
    """
    if not _puede_generar_documentos(request):
        messages.error(request, 'No tienes permiso para acceder al generador de documentos.')
        return redirect('dashboard_asesor')
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)

    # Obtener machotes activos
    machotes_qs = Machote.objects.filter(activo=True)

    # Si el expediente tiene tipo de despido, preferir machotes de ese tipo
    if expediente.tipo_despido:
        machotes_qs = machotes_qs.filter(
            Q(tipo_despido=expediente.tipo_despido) | Q(tipo_despido__isnull=True)
        )

    machotes = machotes_qs.order_by('categoria', 'orden', 'nombre')

    # Agrupar por categoría
    from collections import defaultdict
    machotes_agrupados = defaultdict(list)
    for m in machotes:
        machotes_agrupados[m.get_categoria_display()].append(m)

    # Estadísticas de completitud de datos
    campos = get_datos_faltantes(expediente)
    completitud_stats = get_completitud_stats(campos)

    return render(request, 'expedientes/machotes_listar.html', {
        'expediente': expediente,
        'machotes_agrupados': dict(machotes_agrupados),
        'completitud_stats': completitud_stats,
        'ESTADO_COLORS': ESTADO_COLORS,
    })


@login_required
def documento_preparar(request, pk, machote_id):
    """
    Página de preparación previa a generar un documento desde un machote.
    Muestra checklist de datos completos/faltantes, resumen de cálculos,
    y permite generar el documento cuando el usuario esté listo.
    """
    if not _puede_generar_documentos(request):
        messages.error(request, 'No tienes permiso para acceder al generador de documentos.')
        return redirect('dashboard_asesor')
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)
    machote = get_object_or_404(Machote, pk=machote_id, activo=True)

    # Obtener datos de completitud
    calculo = calcular_desde_expediente(expediente)
    campos = get_datos_faltantes(expediente, calculo)
    stats = get_completitud_stats(campos)

    # Obtener marcadores disponibles en el machote
    marcadores_disponibles = machote.get_marcadores_disponibles()

    # Vista previa de los valores que se inyectarán
    preview = get_marcadores(expediente, calculo)
    # Solo mostrar los marcadores que están en el machote
    preview_filtrado = {}
    for m in marcadores_disponibles:
        if m in preview:
            preview_filtrado[m] = preview[m]

    return render(request, 'expedientes/documento_preparar.html', {
        'expediente': expediente,
        'machote': machote,
        'campos': campos,
        'stats': stats,
        'calculo': calculo,
        'marcadores_disponibles': marcadores_disponibles,
        'preview': preview_filtrado or preview,
        'ESTADO_COLORS': ESTADO_COLORS,
    })


@login_required
def machotes_generar(request, pk, machote_id):
    """
    Genera un documento HTML a partir de un machote,
    reemplazando los marcadores con datos del expediente.
    """
    if not _puede_generar_documentos(request):
        messages.error(request, 'No tienes permiso para generar documentos legales.')
        return redirect('dashboard_asesor')
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)
    machote = get_object_or_404(Machote, pk=machote_id, activo=True)

    # Reemplazar marcadores con datos reales (usando módulo especializado)
    contenido = reemplazar_marcadores(machote.contenido_html, expediente)

    # Registrar movimiento
    registrar_movimiento(
        expediente=expediente,
        usuario=request.user,
        accion='actualizacion',
        detalle=f'Documento generado desde machote: {machote.nombre}'
    )

    messages.success(request, f'✅ Documento generado desde "{machote.nombre}". Puedes editarlo antes de descargar.')

    return redirect('machotes_editor', pk=expediente.pk, machote_id=machote.pk)


@login_required
def machotes_editor(request, pk, machote_id):
    """
    Editor WYSIWYG para documentos generados desde machotes.
    Similar al demanda_editor pero para cualquier tipo de machote.
    """
    if not _puede_generar_documentos(request):
        messages.error(request, 'No tienes permiso para editar documentos legales.')
        return redirect('dashboard_asesor')
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)
    machote = get_object_or_404(Machote, pk=machote_id, activo=True)

    # Generar contenido con datos (usando módulo especializado)
    contenido_html = reemplazar_marcadores(machote.contenido_html, expediente)

    return render(request, 'expedientes/machotes_editor.html', {
        'expediente': expediente,
        'machote': machote,
        'contenido_html': contenido_html,
        'machotes_relacionados': Machote.objects.filter(
            activo=True, categoria=machote.categoria
        ).exclude(pk=machote.pk)[:4],
        'ESTADO_COLORS': ESTADO_COLORS,
    })


@login_required
def machotes_descargar(request, pk, machote_id):
    """
    Descarga el documento editado (desde el editor WYSIWYG) como .docx
    """
    if not _puede_generar_documentos(request):
        messages.error(request, 'No tienes permiso para descargar documentos legales.')
        return redirect('dashboard_asesor')
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)
    machote = get_object_or_404(Machote, pk=machote_id, activo=True)

    if request.method != 'POST':
        return redirect('machotes_editor', pk=expediente.pk, machote_id=machote.pk)

    contenido_html = request.POST.get('contenido', '')
    if not contenido_html:
        messages.error(request, 'No hay contenido para generar el documento.')
        return redirect('machotes_editor', pk=expediente.pk, machote_id=machote.pk)

    try:
        doc = generar_demanda_word(expediente, desde_cero=False)
        html_a_docx(contenido_html, doc)

        response = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document'
        )
        nombre_safe = re.sub(r'[^\w\-]', '_', machote.nombre)[:40]
        nombre_archivo = f"{nombre_safe}_{expediente.numero}.docx"
        response['Content-Disposition'] = f'attachment; filename="{nombre_archivo}"'

        doc.save(response)

        registrar_movimiento(
            expediente=expediente,
            usuario=request.user,
            accion='actualizacion',
            detalle=f'Documento descargado desde machote: {machote.nombre}'
        )

        return response

    except Exception as e:
        logger.exception("Error generando documento desde machote %s", machote.nombre)
        messages.error(request, 'Error al generar el documento. Intenta de nuevo.')
        return redirect('machotes_editor', pk=expediente.pk, machote_id=machote.pk)


# ─── Reportes Administrativos ─────────────────────────────────────────────

@login_required
def reportes_admin(request):
    """Vista de reportes administrativos con filtros y estadísticas detalladas."""
    if not hasattr(request.user, 'profile') or request.user.profile.rol not in ['admin', 'superadmin']:
        return redirect('dashboard_asesor')

    # ── Filtros ──────────────────────────────────────────────────────
    filtros = {}
    oficina_filtro = request.GET.get('oficina', '')
    estado_filtro = request.GET.get('estado', '')
    asesor_filtro = request.GET.get('asesor', '')
    fecha_desde = request.GET.get('fecha_desde', '')
    fecha_hasta = request.GET.get('fecha_hasta', '')

    qs = Expediente.objects.select_related('cliente', 'asesor').all()

    if oficina_filtro:
        qs = qs.filter(cliente__oficina=oficina_filtro)
        filtros['oficina'] = oficina_filtro
    if estado_filtro:
        qs = qs.filter(estado=estado_filtro)
        filtros['estado'] = estado_filtro
    if asesor_filtro:
        qs = qs.filter(asesor_id=asesor_filtro)
        filtros['asesor'] = asesor_filtro
    if fecha_desde:
        qs = qs.filter(created_at__date__gte=fecha_desde)
        filtros['fecha_desde'] = fecha_desde
    if fecha_hasta:
        qs = qs.filter(created_at__date__lte=fecha_hasta)
        filtros['fecha_hasta'] = fecha_hasta

    # ── Estadísticas generales (con filtros aplicados) ────────────────
    total_casos = qs.count()
    total_cerrados = qs.filter(estado='cerrado').count()
    total_convenios = qs.filter(estado='convenio').count()
    total_demandas = qs.filter(estado='demanda').count()
    total_monto_reclamado = qs.aggregate(total=Sum('monto_reclamado'))['total'] or 0
    total_monto_convenio = qs.filter(estado='convenio').aggregate(total=Sum('monto_convenio'))['total'] or 0

    # ── Casos por asesor ─────────────────────────────────────────────
    asesor_qs = User.objects.filter(profile__rol='asesor')
    if asesor_filtro:
        asesor_qs = asesor_qs.filter(pk=asesor_filtro)
    asesores = asesor_qs.annotate(
        total_casos=Count('expediente', filter=Q(expediente__in=qs)),
        casos_activos=Count('expediente', filter=Q(expediente__in=qs) & ~Q(expediente__estado='cerrado')),
        casos_cerrados=Count('expediente', filter=Q(expediente__in=qs) & Q(expediente__estado='cerrado')),
        convenios=Count('expediente', filter=Q(expediente__in=qs) & Q(expediente__estado='convenio')),
        demandas=Count('expediente', filter=Q(expediente__in=qs) & Q(expediente__estado='demanda')),
    ).order_by('-total_casos')

    # ── Audiencias semanales ─────────────────────────────────────────
    hoy = timezone.now()
    inicio_semana = hoy - timezone.timedelta(days=hoy.weekday())
    fin_semana = inicio_semana + timezone.timedelta(days=6)
    audiencias_qs = qs.filter(
        fecha_audiencia__date__gte=inicio_semana.date(),
        fecha_audiencia__date__lte=fin_semana.date(),
    ).order_by('fecha_audiencia')

    # ── Convenios (desde finanzas) ───────────────────────────────────
    convenios_data = []
    total_monto_agreements = 0
    total_honorarios = 0
    try:
        from finanzas.models import Agreement, Commission
        ag_qs = Agreement.objects.select_related('cliente', 'oficina', 'responsable').order_by('-fecha')
        ag_qs = _filtro_oficina_office(ag_qs, oficina_filtro)
        if fecha_desde:
            ag_qs = ag_qs.filter(fecha__gte=fecha_desde)
        if fecha_hasta:
            ag_qs = ag_qs.filter(fecha__lte=fecha_hasta)
        convenios_data = ag_qs[:20]
        total_monto_agreements = ag_qs.aggregate(total=Sum('monto_convenio'))['total'] or 0
        total_honorarios = ag_qs.aggregate(total=Sum('honorarios'))['total'] or 0
    except Exception:
        pass

    # ── Comisiones (desde finanzas) ──────────────────────────────────
    comisiones_data = []
    total_monto_comisiones = 0
    comisiones_pendientes = 0
    try:
        from finanzas.models import Commission
        com_qs = Commission.objects.select_related('asesor', 'oficina', 'expediente').order_by('-fecha')
        com_qs = _filtro_oficina_office(com_qs, oficina_filtro)
        if asesor_filtro:
            com_qs = com_qs.filter(asesor_id=asesor_filtro)
        if fecha_desde:
            com_qs = com_qs.filter(fecha__gte=fecha_desde)
        if fecha_hasta:
            com_qs = com_qs.filter(fecha__lte=fecha_hasta)
        comisiones_data = com_qs[:20]
        total_monto_comisiones = com_qs.filter(estado='pagada').aggregate(total=Sum('monto_comision'))['total'] or 0
        comisiones_pendientes = com_qs.filter(estado='pendiente').aggregate(total=Sum('monto_comision'))['total'] or 0
    except Exception:
        pass

    # ── Oficinas disponibles ─────────────────────────────────────────
    oficinas = Cliente.OFICINA_CHOICES
    asesores_list = User.objects.filter(profile__rol='asesor').order_by('first_name', 'username')
    estados = Expediente.ESTADO_CHOICES

    context = {
        'asesores': asesores,
        'audiencias_semanales': audiencias_qs,
        'total_casos': total_casos,
        'total_cerrados': total_cerrados,
        'total_convenios': total_convenios,
        'total_demandas': total_demandas,
        'total_monto_reclamado': total_monto_reclamado,
        'total_monto_convenio': total_monto_convenio,
        'inicio_semana': inicio_semana,
        'fin_semana': fin_semana,
        'ESTADO_COLORS': ESTADO_COLORS,
        # Filtros
        'oficinas': oficinas,
        'asesores_list': asesores_list,
        'estados': estados,
        'filtros': filtros,
        'oficina_filtro': oficina_filtro,
        'estado_filtro': estado_filtro,
        'asesor_filtro': asesor_filtro,
        'fecha_desde': fecha_desde,
        'fecha_hasta': fecha_hasta,
        # Convenios y comisiones
        'convenios_data': convenios_data,
        'total_monto_agreements': total_monto_agreements,
        'total_honorarios': total_honorarios,
        'comisiones_data': comisiones_data,
        'total_monto_comisiones': total_monto_comisiones,
        'comisiones_pendientes': comisiones_pendientes,
    }

    return render(request, 'expedientes/reportes_admin.html', context)


# ═══════════════════════════════════════════════════════════════════════════
#  Automatización de Conciliación — ASÍNCRONA (threading)
# ═══════════════════════════════════════════════════════════════════════════

def _directorio_screenshots_tarea(task_id):
    """
    Directorio MEDIA donde la automatización guarda screenshots/PDF de una tarea.
    Al estar bajo MEDIA_ROOT, las capturas son servibles por URL y la página
    de progreso puede mostrarlas como espejo en vivo.
    """
    return Path(settings.MEDIA_ROOT) / 'conciliacion' / f'tarea_{task_id}'


def _screenshots_servibles(task):
    """
    Devuelve las URLs de los screenshots de la tarea (para el espejo en vivo).

    Las URLs apuntan a la vista autenticada `conciliacion_screenshot`, que
    valida que el usuario tenga acceso al expediente antes de servir el archivo
    (las capturas contienen PII de clientes y no deben ser públicas).
    """
    # Si ya terminó y hay URLs guardadas en screenshots_json, convertirlas
    # (guardan /media/... directo) a la vista autenticada.
    if task.screenshots_json:
        try:
            urls = json.loads(task.screenshots_json)
            if urls:
                return [
                    reverse('conciliacion_screenshot', args=[task.pk, Path(u).name])
                    for u in urls if u
                ]
        except (ValueError, TypeError):
            pass

    # En ejecución: escanear el directorio de la tarea (capturas parciales)
    directorio = _directorio_screenshots_tarea(task.pk)
    try:
        if directorio.exists():
            pngs = sorted(directorio.glob('*.png'), key=lambda p: p.stat().st_mtime)
            return [
                reverse('conciliacion_screenshot', args=[task.pk, p.name])
                for p in pngs
            ]
    except Exception:
        pass
    return []


@login_required
def conciliacion_screenshot(request, task_pk, nombre_archivo):
    """
    Sirve un screenshot de una tarea de conciliación (espejo en vivo).

    Requiere login y acceso al expediente de la tarea (misma regla que
    conciliacion_estado). Sanitiza el nombre del archivo para evitar
    path traversal.
    """
    task = get_object_or_404(TareaConciliacion.objects.select_related('expediente'), pk=task_pk)

    # Misma validación de acceso que conciliacion_estado
    expedientes_qs = get_expedientes_queryset(request.user)
    if not expedientes_qs.filter(pk=task.expediente.pk).exists():
        raise Http404

    # Sanitizar: solo el nombre del archivo (sin rutas)
    nombre = Path(nombre_archivo).name
    ruta = _directorio_screenshots_tarea(task.pk) / nombre
    if not ruta.is_file():
        raise Http404

    response = FileResponse(ruta.open('rb'), content_type='image/png')
    response['Cache-Control'] = 'no-store'  # espejo en vivo: no cachear
    return response


def _ejecutar_conciliacion_en_hilo(task_id):
    """
    Ejecuta la automatización de conciliación en un hilo separado.

    Esto evita que el HTTP request se bloquee durante los 30-90 segundos
    que tarda Playwright en navegar y llenar el formulario del portal.

    Los screenshots y el PDF se guardan bajo MEDIA_ROOT para que el asesor
    pueda ver el navegador en vivo (espejo) y descargar el acuse.
    """
    from django.db import close_old_connections
    import traceback

    close_old_connections()
    logger.info(f'[Hilo] Iniciando tarea de conciliación #{task_id}')

    # Variable para asegurar que el estado se guarde siempre
    task_obj = None

    try:
        # Marcar como ejecutando
        task = TareaConciliacion.objects.get(pk=task_id)
        task_obj = task
        task.estado = 'ejecutando'
        task.save(update_fields=['estado'])
        logger.info(f'[Hilo] Tarea #{task_id} marcada como ejecutando')

        close_old_connections()

        # Directorio servible para screenshots y PDF (media/conciliacion/tarea_X)
        download_dir = _directorio_screenshots_tarea(task_id)
        download_dir.mkdir(parents=True, exist_ok=True)

        # Ejecutar la automatización (esto puede tomar 30-90 segundos)
        logger.info(f'[Hilo] Llamando enviar_conciliacion para expediente {task.expediente_id}...')
        resultado = enviar_conciliacion(
            task.expediente,
            usuario=task.usuario,
            headless=True,  # Siempre headless en background
            download_dir=str(download_dir),
        )
        logger.info(f'[Hilo] enviar_conciliacion terminó: success={resultado.success}')

        close_old_connections()

        # Recargar la tarea desde la BD (por si cambió entre tanto)
        task.refresh_from_db()

        if resultado.success:
            task.estado = 'completado'
            task.folio = resultado.folio or ''
            task.pdf_path = resultado.pdf_path or ''
            logger.info(f'[Hilo] Tarea #{task_id} exitosa. Folio: {resultado.folio}')
        else:
            task.estado = 'fallido'
            task.error = resultado.error or 'Error desconocido al enviar al portal'
            logger.warning(f'[Hilo] Tarea #{task_id} falló: {task.error[:200]}')

        task.detalle = resultado.detalle or ''
        if resultado.screenshots:
            # Convertir rutas absolutas → URLs servibles /media/...
            task.screenshots_json = json.dumps(
                screenshots_a_urls(resultado.screenshots)
            )
        else:
            task.screenshots_json = ''
        task.completed_at = timezone.now()
        task.save()

        logger.info(f'[Hilo] Tarea #{task_id} completada: {task.estado}')

    except Exception as e:
        close_old_connections()
        tb = traceback.format_exc()
        logger.exception(f'[Hilo] Error en tarea de conciliación #{task_id}')
        try:
            if task_obj is None:
                task_obj = TareaConciliacion.objects.get(pk=task_id)
            task_obj.estado = 'fallido'
            task_obj.error = f'{type(e).__name__}: {str(e)[:500]}'
            task_obj.detalle = f'Traceback:\n{tb[:2000]}'
            task_obj.completed_at = timezone.now()
            task_obj.save(update_fields=['estado', 'error', 'detalle', 'completed_at'])
            logger.info(f'[Hilo] Tarea #{task_id} error guardado en BD')
        except Exception as save_err:
            logger.exception(f'[Hilo] Error CRÍTICO: no se pudo guardar el error de la tarea #{task_id}: {save_err}')
            # Último recurso: log the traceback
            logger.error(f'[Hilo] Error original:\n{tb}')


@login_required
def enviar_conciliacion_automation(request, pk):
    """
    Vista que inicia el envío automático al portal de conciliación.

    AHORA ES ASÍNCRONA: crea una tarea en BD, la ejecuta en un hilo
    separado y redirige a una página de progreso para evitar timeouts.
    """
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)

    # Verificar que el expediente tenga datos mínimos
    try:
        _validar_curp(expediente.cliente.curp)
    except CurpInvalidoError as e:
        messages.error(request, str(e))
        return redirect('expediente_detail', pk=expediente.pk)

    if not expediente.cliente.telefono:
        messages.error(request, 'El cliente debe tener teléfono registrado.')
        return redirect('expediente_detail', pk=expediente.pk)

    if request.method == 'POST':
        modo = request.POST.get('modo', 'automatico')

        if modo == 'extension':
            # ── Modo Extensión: NO se lanza el navegador headless ─────────
            # Se crea la tarea en 'pendiente' para que la Extensión de Chrome
            # del asesor la tome, llene el portal en su propio navegador y
            # reporte el folio/acuse a la app.
            task = TareaConciliacion.objects.create(
                expediente=expediente,
                usuario=request.user,
                estado='pendiente',
                modo='extension',
            )
            messages.info(
                request,
                '📲 Tarea creada. Abre la Extensión de Chrome para llenar la solicitud '
                'en tu navegador y guardar el acuse.'
            )
            return redirect('extension_config')

        # Crear la tarea en la BD
        task = TareaConciliacion.objects.create(
            expediente=expediente,
            usuario=request.user,
            estado='pendiente',
            modo=modo,
        )

        # Iniciar la ejecución en un hilo separado
        if _celery_disponible():
            ejecutar_conciliacion_task.delay(task.pk)
        else:
            hilo = threading.Thread(
                target=_ejecutar_conciliacion_en_hilo,
                args=(task.pk,),
                daemon=False,  # Non-daemon: sobrevive si Gunicorn recicla el worker
            )
            hilo.daemon = False
            hilo.start()

        messages.info(request, '🚀 Iniciando envío automático al portal de conciliación...')
        return redirect('conciliacion_procesando', task_pk=task.pk)

    # GET: mostrar página de confirmación
    from .conciliacion_automation import citados_de_cliente
    return render(request, 'expedientes/conciliacion_confirmar.html', {
        'expediente': expediente,
        'ESTADO_COLORS': ESTADO_COLORS,
        'citados': citados_de_cliente(expediente.cliente),
    })


@login_required
def extension_descargar_paquete(request):
    """
    Empaqueta la carpeta extension/ en un .zip y lo descarga.

    El usuario descarga el paquete y lo carga en chrome://extensions
    (Modo desarrollador → Cargar descomprimida → seleccionar el .zip extraído).
    """
    import io as _io
    import zipfile as _zipfile

    carpeta_extension = Path(settings.BASE_DIR) / 'extension'
    if not carpeta_extension.exists():
        return HttpResponse('La carpeta de la extensión no está disponible en este servidor.', status=404)

    buffer = _io.BytesIO()
    with _zipfile.ZipFile(buffer, 'w', _zipfile.ZIP_DEFLATED) as zf:
        for archivo in sorted(carpeta_extension.rglob('*')):
            if archivo.is_file():
                # Ruta relativa dentro del zip (extension/...)
                zf.write(archivo, archivo.relative_to(carpeta_extension.parent))
    buffer.seek(0)

    response = HttpResponse(buffer.getvalue(), content_type='application/zip')
    response['Content-Disposition'] = 'attachment; filename="conciliacion_bc_extension.zip"'
    return response


@login_required
def extension_config(request):
    """
    Página de configuración de la Extensión de Chrome.

    Muestra al asesor su token personal (para conectarla con la app) e
    instrucciones paso a paso para instalarla y usarla.
    """
    from accounts.models import UserProfile
    profile, _ = UserProfile.objects.get_or_create(user=request.user)

    # Generar token si por alguna razón no tiene (migración de datos viejos)
    if not profile.api_token:
        profile.save()  # save() auto-genera si está vacío
        profile.refresh_from_db()

    # Tareas pendientes que esperan a la extensión
    tareas_pendientes = TareaConciliacion.objects.filter(
        expediente__in=get_expedientes_queryset(request.user),
        estado='pendiente',
    ).select_related('expediente', 'expediente__cliente').order_by('-created_at')[:10]

    return render(request, 'expedientes/extension_config.html', {
        'token': profile.api_token,
        'tareas_pendientes': tareas_pendientes,
        'ESTADO_COLORS': ESTADO_COLORS,
    })


@login_required
@require_POST
def extension_regenerar_token(request):
    """Regenera el token API del usuario (invalida el anterior)."""
    from accounts.models import UserProfile
    profile, _ = UserProfile.objects.get_or_create(user=request.user)
    nuevo = profile.regenerar_token()
    messages.success(request, '🔑 Token regenerado. Actualízalo en las opciones de la extensión.')
    return redirect('extension_config')


@login_required
@require_POST
def extension_limpiar_tareas(request):
    """Elimina todas las tareas de conciliación pendientes del usuario."""
    tareas = TareaConciliacion.objects.filter(
        expediente__in=get_expedientes_queryset(request.user),
        estado='pendiente',
    )
    count = tareas.count()
    tareas.delete()
    if count:
        messages.success(request, f'🗑️ {count} tarea{"s" if count != 1 else ""} pendiente{ "s" if count != 1 else ""} eliminada{ "s" if count != 1 else ""}.')
    else:
        messages.info(request, 'No había tareas pendientes que limpiar.')
    return redirect('extension_config')


@login_required
def conciliacion_estado(request, task_pk):
    """
    API JSON: retorna el estado actual de una tarea de conciliación.
    Usado por la página de progreso para polling vía JavaScript.
    """
    task = get_object_or_404(TareaConciliacion.objects.select_related('expediente'), pk=task_pk)

    # Asegurar que el usuario tenga acceso al expediente
    expedientes_qs = get_expedientes_queryset(request.user)
    if not expedientes_qs.filter(pk=task.expediente.pk).exists():
        return JsonResponse({'error': 'No autorizado'}, status=403)

    # Screenshots para el espejo en vivo (URLs servibles /media/...)
    screenshots = _screenshots_servibles(task)

    data = {
        'task_id': task.pk,
        'estado': task.estado,
        'expediente_id': task.expediente_id,
        'expediente_numero': task.expediente.numero,
        'folio': task.folio,
        'error': task.error,
        'detalle': task.detalle,
        'screenshots': screenshots,
        'screenshot_actual': screenshots[-1] if screenshots else '',
        'created_at': task.created_at.isoformat() if task.created_at else None,
        'completed_at': task.completed_at.isoformat() if task.completed_at else None,
    }

    return JsonResponse(data)


@login_required
def conciliacion_procesando(request, task_pk):
    """
    Página de progreso: muestra una animación mientras se ejecuta
    la automatización en segundo plano y redirige cuando termina.
    """
    task = get_object_or_404(TareaConciliacion, pk=task_pk)

    # Asegurar que el usuario tenga acceso al expediente
    expedientes_qs = get_expedientes_queryset(request.user)
    if not expedientes_qs.filter(pk=task.expediente.pk).exists():
        messages.error(request, 'No tienes acceso a este expediente.')
        return redirect('dashboard_redirect')

    # Diagnóstico: detectar si Celery/Redis está disponible
    celery_disponible = _celery_disponible()
    modo_ejecucion = 'celery' if celery_disponible else 'hilo (fallback)'

    return render(request, 'expedientes/conciliacion_procesando.html', {
        'task': task,
        'expediente': task.expediente,
        'celery_disponible': celery_disponible,
        'modo_ejecucion': modo_ejecucion,
        'ESTADO_COLORS': ESTADO_COLORS,
    })


@login_required
def reintentar_conciliacion(request, task_pk):
    """
    Reintenta una tarea de conciliación fallida.
    Crea una nueva tarea para el mismo expediente y la ejecuta en un hilo.
    """
    task_original = get_object_or_404(TareaConciliacion, pk=task_pk)

    # Verificar que el usuario tenga acceso al expediente
    expedientes_qs = get_expedientes_queryset(request.user)
    expediente = get_object_or_404(expedientes_qs, pk=task_original.expediente.pk)

    # Verificar datos mínimos
    try:
        _validar_curp(expediente.cliente.curp)
    except CurpInvalidoError as e:
        messages.error(request, str(e))
        return redirect('expediente_detail', pk=expediente.pk)

    if not expediente.cliente.telefono:
        messages.error(request, 'El cliente debe tener teléfono registrado.')
        return redirect('expediente_detail', pk=expediente.pk)

    # Evitar reintentos duplicados si ya hay una tarea en progreso
    tarea_existente = expediente.tareas_conciliacion.filter(
        estado__in=['pendiente', 'ejecutando']
    ).first()
    if tarea_existente:
        messages.warning(request, 'Ya hay un envío en progreso para este expediente. Espera a que termine.')
        return redirect('conciliacion_procesando', task_pk=tarea_existente.pk)

    # Crear nueva tarea
    task = TareaConciliacion.objects.create(
        expediente=expediente,
        usuario=request.user,
        estado='pendiente',
        modo=task_original.modo or 'automatico',
    )

    # Iniciar la ejecución en un hilo separado
    if _celery_disponible():
        ejecutar_conciliacion_task.delay(task.pk)
    else:
        hilo = threading.Thread(
            target=_ejecutar_conciliacion_en_hilo,
            args=(task.pk,),
            daemon=False,  # Non-daemon: sobrevive si Gunicorn recicla el worker
        )
        hilo.daemon = False
        hilo.start()

    messages.info(request, '🚀 Reintentando envío automático al portal de conciliación...')
    return redirect('conciliacion_procesando', task_pk=task.pk)



@login_required
def subir_conciliacion_pdf(request, pk):
    """
    Permite al usuario subir manualmente un PDF de conciliación (acuse) descargado
    desde el portal del gobierno. Extrae los datos del acuse y muestra una vista
    previa para que el asesor confirme qué campos popular en el expediente.
    """
    from .acuse_parser import parsear_acuse_pdf

    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)

    if request.method == 'POST' and request.FILES.get('pdf'):
        pdf_file = request.FILES['pdf']

        if not pdf_file.name.lower().endswith('.pdf'):
            messages.error(request, 'Solo se aceptan archivos PDF.')
            return redirect('expediente_detail', pk=expediente.pk)

        contenido_bytes = pdf_file.read()

        # Límite de tamaño: un acuse oficial pesa ~50-200KB
        MAX_ACUSE_SIZE = 2 * 1024 * 1024  # 2 MB
        if len(contenido_bytes) > MAX_ACUSE_SIZE:
            messages.error(request, 'El PDF es demasiado grande (máximo 2 MB).')
            return redirect('expediente_detail', pk=expediente.pk)

        # Parsear todos los datos del acuse (folio, solicitante, citado, fechas...)
        datos = parsear_acuse_pdf(contenido_bytes)

        # Guardar el PDF en sesión (pequeño, ~50KB) para la vista previa de confirmación
        # El contenido se guarda en base64 (seguro para cualquier sesión JSON) y las
        # fechas se serializan como ISO.
        import base64
        datos_sesion = {}
        for k, v in datos.items():
            if hasattr(v, 'isoformat'):
                datos_sesion[k] = v.isoformat()
            else:
                datos_sesion[k] = v
        request.session['acuse_pendiente'] = {
            'nombre_archivo': pdf_file.name,
            'contenido_b64': base64.b64encode(contenido_bytes).decode('ascii'),
            'datos': datos_sesion,
        }
        request.session.modified = True

        return redirect('acuse_vista_previa', pk=expediente.pk)

    return redirect('expediente_detail', pk=expediente.pk)


@login_required
def acuse_vista_previa(request, pk):
    """
    Muestra los datos detectados en el acuse subido para que el asesor
    confirme qué campos se aplican al expediente/cliente.
    """
    from datetime import date as _date
    from .acuse_parser import mapear_campos_modelo

    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)
    pendiente = request.session.get('acuse_pendiente')

    if not pendiente:
        messages.info(request, 'No hay un acuse pendiente de confirmación.')
        return redirect('expediente_detail', pk=expediente.pk)

    # Reconstruir fechas desde ISO
    datos = dict(pendiente.get('datos', {}))
    for campo in ('fecha_solicitud', 'fecha_conflicto'):
        if datos.get(campo):
            try:
                datos[campo] = _date.fromisoformat(datos[campo])
            except (ValueError, TypeError):
                datos.pop(campo, None)

    campos = mapear_campos_modelo(datos, expediente)

    return render(request, 'expedientes/acuse_vista_previa.html', {
        'expediente': expediente,
        'datos': datos,
        'campos': campos,
        'nombre_archivo': pendiente.get('nombre_archivo', 'acuse.pdf'),
        'ESTADO_COLORS': ESTADO_COLORS,
    })


@login_required
@require_POST
def confirmar_acuse_datos(request, pk):
    """
    Aplica al expediente/cliente los campos que el asesor seleccionó
    de la vista previa del acuse, y guarda el PDF como Documento.
    """
    from datetime import date as _date
    import base64
    from django.core.files.base import ContentFile

    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)
    pendiente = request.session.get('acuse_pendiente')

    if not pendiente:
        messages.error(request, 'La sesión del acuse expiró. Vuelve a subir el PDF.')
        return redirect('expediente_detail', pk=expediente.pk)

    # Modo "solo guardar PDF": subir el acuse sin aplicar datos (sin folio)
    if request.POST.get('accion') == 'solo_guardar':
        try:
            contenido_bytes = base64.b64decode(pendiente['contenido_b64'])
            doc = Documento(
                expediente=expediente,
                descripcion='Acuse de Conciliación - Folio: Pendiente',
                tipo='citatorio',
                subido_por=request.user,
            )
            doc.archivo.save(pendiente.get('nombre_archivo', 'acuse_conciliacion.pdf'),
                             ContentFile(contenido_bytes), save=True)
            registrar_movimiento(
                expediente=expediente,
                usuario=request.user,
                accion='subida_documento',
                detalle='Acuse de conciliación subido (sin datos extraídos)'
            )
            request.session.pop('acuse_pendiente', None)
            messages.success(request, '✅ Acuse guardado como documento. No se detectaron datos para aplicar.')
        except Exception as e:
            logger.warning('No se pudo guardar el PDF del acuse: %s', e)
            messages.error(request, 'No se pudo guardar el PDF del acuse.')
        return redirect('expediente_detail', pk=expediente.pk)

    seleccionados = request.POST.getlist('campos')
    if not seleccionados:
        # Si no se seleccionó nada, solo guardar el PDF sin popular datos
        request.session.pop('acuse_pendiente', None)
        messages.warning(request, 'No se aplicaron datos del acuse. El PDF no se guardó.')
        return redirect('expediente_detail', pk=expediente.pk)

    # Reconstruir datos y fechas
    datos = dict(pendiente.get('datos', {}))
    for campo in ('fecha_solicitud', 'fecha_conflicto'):
        if datos.get(campo):
            try:
                datos[campo] = _date.fromisoformat(datos[campo])
            except (ValueError, TypeError):
                datos.pop(campo, None)

    cliente = expediente.cliente
    campos_aplicados = []

    if 'folio' in seleccionados and datos.get('folio'):
        expediente.folio = datos['folio']
        expediente.fecha_tramite = datos.get('fecha_solicitud') or timezone.now().date()
        campos_aplicados.append('folio')

    if 'fecha_solicitud' in seleccionados and datos.get('fecha_solicitud'):
        expediente.fecha_tramite = datos['fecha_solicitud']
        campos_aplicados.append('fecha de solicitud')

    if 'nombre' in seleccionados and datos.get('solicitante'):
        nuevo_nombre = (datos['solicitante'] or '').strip()
        if nuevo_nombre and cliente.nombre.strip() != nuevo_nombre:
            cliente.nombre = nuevo_nombre
            campos_aplicados.append('nombre del solicitante')

    if 'citado' in seleccionados and datos.get('citado'):
        nuevo_citado = (datos['citado'] or '').strip()
        if nuevo_citado and cliente.empresa.strip() != nuevo_citado:
            cliente.empresa = nuevo_citado
            cliente.empresa_razon_social = nuevo_citado
            campos_aplicados.append('empresa citada')

    if 'fecha_conflicto' in seleccionados and datos.get('fecha_conflicto'):
        # La fecha del conflicto es la fecha de salida/despido del trabajador
        cliente.fecha_salida = datos['fecha_conflicto']
        campos_aplicados.append('fecha del conflicto')

    if 'tipo_despido' in seleccionados and datos.get('tipo_despido'):
        expediente.tipo_despido = datos['tipo_despido']
        campos_aplicados.append('tipo de despido')

    if 'unidad' in seleccionados and datos.get('unidad'):
        solicitud, _ = SolicitudConciliacion.objects.get_or_create(expediente=expediente)
        solicitud.unidad_sede = datos['unidad']
        solicitud.save(update_fields=['unidad_sede'])
        campos_aplicados.append('unidad de conciliación')

    # Cambiar estado: nuevo → solicitud (el acuse ya se registró)
    if expediente.estado == 'nuevo' and 'solicitud' in Expediente.TRANSICIONES.get('nuevo', []):
        expediente.estado = 'solicitud'

    expediente.save()
    cliente.save()

    # Guardar el PDF como Documento
    folio = datos.get('folio', '')
    try:
        contenido_bytes = base64.b64decode(pendiente['contenido_b64'])
        doc = Documento(
            expediente=expediente,
            descripcion=f'Acuse de Conciliación - Folio: {folio or "Pendiente"}',
            tipo='citatorio',
            subido_por=request.user,
        )
        doc.archivo.save(pendiente.get('nombre_archivo', 'acuse_conciliacion.pdf'),
                         ContentFile(contenido_bytes), save=True)
    except Exception as e:
        logger.warning('No se pudo guardar el PDF del acuse: %s', e)

    # Registrar la tarea de conciliación completada
    TareaConciliacion.objects.create(
        expediente=expediente,
        usuario=request.user,
        estado='completado',
        folio=folio or '',
        detalle=(f'Acuse subido manualmente. Folio: {folio or "No detectado"}. '
                 f'Campos aplicados: {", ".join(campos_aplicados)}.'),
        modo='automatico',
        completed_at=timezone.now(),
    )

    registrar_movimiento(
        expediente=expediente,
        usuario=request.user,
        accion='actualizacion',
        detalle=(f'Acuse de conciliación subido. Folio: {folio or "No detectado"}. '
                 f'Campos aplicados: {", ".join(campos_aplicados)}.')
    )

    request.session.pop('acuse_pendiente', None)

    if folio:
        messages.success(request, f'✅ Acuse registrado. Folio: {folio}')
    else:
        messages.success(request, '✅ Acuse guardado y datos aplicados al expediente.')

    return redirect('expediente_detail', pk=expediente.pk)


@login_required
def descargar_conciliacion_pdf(request, pk):
    """
    Genera y descarga un PDF del formulario de conciliación prellenado
    con todos los datos del expediente, listo para imprimir y presentar
    en el Centro de Conciliación Laboral.

    Alternativa al envio automático (Playwright) que evita los problemas
    de automatización con el portal del gobierno.
    """
    expediente = get_object_or_404(get_expedientes_queryset(request.user), pk=pk)

    try:
        from weasyprint import HTML

        html_string = render_to_string('expedientes/pdf_conciliacion_form.html', {
            'expediente': expediente,
            'hoy': timezone.now(),
        })

        nombre_archivo = f'Solicitud_Conciliacion_{expediente.numero}.pdf'

        response = HttpResponse(content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{nombre_archivo}"'

        HTML(string=html_string).write_pdf(response)

        return response

    except ImportError:
        messages.error(request, 'WeasyPrint no está instalado. Contacta al administrador.')
        return redirect('expediente_detail', pk=expediente.pk)
    except Exception as e:
        logger.exception('Error generando PDF de conciliación para expediente %s', expediente.numero)
        messages.error(request, f'Error al generar el PDF: {e}')
        return redirect('expediente_detail', pk=expediente.pk)


# ─── Importación CLT.xlsx desde el navegador ───────────────────────────────

from .management.commands.importar_clt import (
    leer_filas as clt_leer_filas,
    importar_filas as clt_importar_filas,
    crear_asesores as clt_crear_asesores,
    _nombre_usuario as clt_nombre_usuario,
)


@login_required
def importar_clt_web(request):
    """
    Sube CLT.xlsx desde el navegador, muestra vista previa de las citas
    detectadas y permite confirmar la importación (crea Cliente + Expediente
    con fecha de audiencia). Solo admin/superadmin.
    """
    if not hasattr(request.user, 'profile') or request.user.profile.rol not in ['admin', 'superadmin']:
        messages.error(request, 'No tienes permisos para importar citas CLT.')
        return redirect('dashboard_admin')

    # ── Paso 2: Confirmar importación ─────────────────────────────────
    if request.method == 'POST' and request.POST.get('confirmar'):
        import os
        ruta = request.session.get('clt_import_path')
        if not ruta or not os.path.exists(ruta):
            messages.error(request, 'El archivo ya no está disponible. Vuelve a subirlo.')
            return redirect('importar_clt_web')

        try:
            filas = clt_leer_filas(ruta, '')
        except Exception as e:
            logger.exception('Error re-leyendo CLT.xlsx al confirmar')
            messages.error(request, f'No se pudo re-leer el archivo: {e}')
            return redirect('importar_clt_web')

        # Crear asesores que falten (opción marcada)
        creados, existentes = [], []
        if request.POST.get('crear_asesores') == 'on':
            nombres = {f['asesor'] for f in filas} | {f['asesor2'] for f in filas}
            nombres = {n for n in nombres if n and n not in ('N/A',)}
            creados, existentes = clt_crear_asesores(nombres)

        stats = clt_importar_filas(filas)

        # Limpiar archivo temporal
        try:
            os.remove(ruta)
        except OSError:
            pass
        request.session.pop('clt_import_path', None)

        return render(request, 'expedientes/clt_importar.html', {
            'resultado': stats,
            'asesores_creados': creados,
            'asesores_existentes': existentes,
            'total_citas': len(filas),
            'nombre_archivo': request.session.pop('clt_import_nombre', ''),
            'ESTADO_COLORS': ESTADO_COLORS,
        })

    # ── Paso 1: Subir archivo y previsualizar ─────────────────────────
    if request.method == 'POST' and request.FILES.get('archivo'):
        archivo = request.FILES['archivo']
        if not archivo.name.lower().endswith('.xlsx'):
            messages.error(request, 'El archivo debe tener extensión .xlsx')
            return redirect('importar_clt_web')

        import os
        import time
        import uuid
        from django.conf import settings

        dir_tmp = os.path.join(settings.MEDIA_ROOT, 'clt_imports')
        os.makedirs(dir_tmp, exist_ok=True)

        # Limpiar archivos temporales abandonados (> 1 día) para no acumular basura
        try:
            ahora = time.time()
            for viejo in os.listdir(dir_tmp):
                ruta_viejo = os.path.join(dir_tmp, viejo)
                if os.path.isfile(ruta_viejo) and ahora - os.path.getmtime(ruta_viejo) > 86400:
                    os.remove(ruta_viejo)
        except OSError:
            pass

        ruta = os.path.join(dir_tmp, f'clt_{uuid.uuid4().hex}.xlsx')
        with open(ruta, 'wb') as destino:
            for chunk in archivo.chunks():
                destino.write(chunk)

        try:
            filas = clt_leer_filas(ruta, '')
        except Exception as e:
            logger.exception('Error leyendo CLT.xlsx subido: %s', archivo.name)
            try:
                os.remove(ruta)
            except OSError:
                pass
            messages.error(request, f'No se pudo leer el archivo: {e}')
            return redirect('importar_clt_web')

        if not filas:
            try:
                os.remove(ruta)
            except OSError:
                pass
            messages.error(request, 'No se encontraron citas en el archivo. Verifica que tenga filas con datos.')
            return redirect('importar_clt_web')

        request.session['clt_import_path'] = ruta
        request.session['clt_import_nombre'] = archivo.name

        # Resumen por hoja para la vista previa
        from collections import Counter
        hojas = Counter(f['hoja'] for f in filas)

        return render(request, 'expedientes/clt_importar.html', {
            'filas': filas,
            'total_citas': len(filas),
            'hojas': dict(hojas),
            'nombre_archivo': archivo.name,
            'vista_previa': True,
            'ESTADO_COLORS': ESTADO_COLORS,
        })

    # ── GET: formulario inicial ──────────────────────────────────────
    return render(request, 'expedientes/clt_importar.html', {
        'ESTADO_COLORS': ESTADO_COLORS,
    })


# ─── Generador de CURP (independiente) ─────────────────────────────────────

@login_required
def generador_curp(request):
    """
    Herramienta independiente tipo boxfactura.com/calculadora/curp.
    Genera la CURP en vivo conforme el usuario escribe sus datos, muestra
    el desglose por sección (letras, fecha, sexo, entidad, consonantes,
    homoclave) y también valida una CURP existente.

    Todo el cálculo ocurre en el navegador (JS puro); esta vista solo
    sirve la plantilla.
    """
    return render(request, 'expedientes/curp_generador.html', {
        'ESTADO_COLORS': ESTADO_COLORS,
    })


# ─── Catálogo de Machotes (a la mano) ───────────────────────────────────

@login_required
def machotes_catalogo(request):
    """
    Catálogo general de machotes (plantillas) disponible para la abogada,
    administrativos y superadmin. Muestra todos los machotes activos
    agrupados por categoría con vista previa de su contenido.

    Soporta búsqueda por texto (?q=) en nombre/descripción/archivo/contenido
    y filtro por categoría (?categoria=clave). Ambos pueden combinarse.
    """
    if not _puede_generar_documentos(request):
        messages.error(request, 'No tienes permiso para acceder al catálogo de machotes.')
        return redirect('dashboard_redirect')

    from collections import Counter, defaultdict
    from django.db.models import Q

    q = (request.GET.get('q') or '').strip()
    categoria_filtro = request.GET.get('categoria') or ''

    base = _get_machotes_queryset()
    machotes = base

    if categoria_filtro:
        machotes = machotes.filter(categoria=categoria_filtro)
    if q:
        machotes = machotes.filter(
            Q(nombre__icontains=q)
            | Q(descripcion__icontains=q)
            | Q(archivo_origen__icontains=q)
            | Q(contenido_html__icontains=q)
        )

    machotes_agrupados = defaultdict(list)
    for m in machotes:
        machotes_agrupados[m.get_categoria_display()].append(m)

    # Conteo de machotes por categoría (para el selector de filtro)
    conteo_categorias = Counter(base.values_list('categoria', flat=True))

    return render(request, 'expedientes/machotes_catalogo.html', {
        'machotes_agrupados': dict(machotes_agrupados),
        'total_machotes': sum(len(v) for v in machotes_agrupados.values()),
        'total_sin_filtros': base.count(),
        'q': q,
        'categoria_filtro': categoria_filtro,
        'categorias_disponibles': Machote.CATEGORIA_CHOICES,
        'categorias_dict': dict(Machote.CATEGORIA_CHOICES),
        'conteo_categorias': dict(conteo_categorias),
        'ESTADO_COLORS': ESTADO_COLORS,
    })


@login_required
def machote_editar(request, machote_id):
    """
    Edita un machote de la librería: metadatos (nombre, categoría, tipo de
    despido...) y su contenido HTML con marcadores {{ }} reutilizables.
    (Editor de plantilla, sin datos de expediente).
    """
    if not _puede_generar_documentos(request):
        messages.error(request, 'No tienes permiso para editar machotes.')
        return redirect('machotes_catalogo')
    machote = get_object_or_404(Machote, pk=machote_id, activo=True)

    if request.method == 'POST':
        form = MachoteForm(request.POST, instance=machote)
        contenido = request.POST.get('contenido', '')
        if form.is_valid() and contenido.strip():
            machote = form.save(commit=False)
            machote.contenido_html = contenido
            machote.save()
            messages.success(request, f'✅ Machote "{machote.nombre}" actualizado.')
            return redirect('machotes_catalogo')
        else:
            messages.error(
                request,
                'Corrige los errores del formulario o verifica que el contenido no esté vacío.'
            )
    else:
        form = MachoteForm(instance=machote)

    return render(request, 'expedientes/machote_editar.html', {
        'machote': machote,
        'form': form,
        'contenido_html': machote.contenido_html,
        'ESTADO_COLORS': ESTADO_COLORS,
    })


@login_required
@require_POST
def machote_eliminar(request, machote_id):
    """Elimina un machote de la librería (solo usuarios con permiso de documentos)."""
    if not _puede_generar_documentos(request):
        messages.error(request, 'No tienes permiso para eliminar machotes.')
        return redirect('machotes_catalogo')
    machote = get_object_or_404(Machote, pk=machote_id, activo=True)
    nombre = machote.nombre
    machote.delete()
    messages.success(request, f'🗑️ Machote "{nombre}" eliminado de la librería.')
    return redirect('machotes_catalogo')


@login_required
@require_POST
def machote_renombrar(request, machote_id):
    """
    Renombra un machote de la librería (solo el nombre).

    Acción ligera para que la abogada y demás usuarios con permiso de
    documentos puedan organizar sus plantillas sin entrar al editor
    completo de contenido.
    """
    if not _puede_generar_documentos(request):
        messages.error(request, 'No tienes permiso para renombrar machotes.')
        return redirect('machotes_catalogo')
    machote = get_object_or_404(Machote, pk=machote_id, activo=True)
    nuevo_nombre = (request.POST.get('nombre') or '').strip()
    if not nuevo_nombre:
        messages.error(request, 'El nombre del machote no puede estar vacío.')
    elif len(nuevo_nombre) > 200:
        messages.error(request, 'El nombre no puede exceder 200 caracteres.')
    else:
        nombre_anterior = machote.nombre
        machote.nombre = nuevo_nombre
        machote.save(update_fields=['nombre', 'updated_at'])
        messages.success(request, f'✏️ Machote renombrado de "{nombre_anterior}" a "{nuevo_nombre}".')

    # Volver a la página desde donde se renombró (ej. dashboard de la abogada)
    # si el destino es relativo/seguro; si no, al catálogo por defecto.
    # (Vista POST-only: el destino se envía siempre en el body del form.)
    destino = (request.POST.get('next') or '').strip()
    from django.utils.http import url_has_allowed_host_and_scheme
    if destino and url_has_allowed_host_and_scheme(destino, allowed_hosts=None, require_https=request.is_secure()):
        return redirect(destino)
    return redirect('machotes_catalogo')


@login_required
def machote_importar_web(request):
    """
    Sube un archivo .docx (nueva demanda u otro documento) desde el navegador
    y lo añade a los machotes como plantilla reutilizable.
    Reutiliza la misma lógica del comando importar_machotes: convierte el
    docx a HTML y reemplaza datos específicos por marcadores {{ variable }}.
    """
    if not _puede_generar_documentos(request):
        messages.error(request, 'No tienes permiso para importar machotes.')
        return redirect('dashboard_redirect')

    if request.method == 'POST' and request.FILES.get('archivo'):
        archivo = request.FILES['archivo']
        if not archivo.name.lower().endswith('.docx'):
            messages.error(request, 'El archivo debe tener extensión .docx')
            return redirect('machote_importar_web')

        import os
        import tempfile

        nombre_archivo = archivo.name
        # Guardar a archivo temporal (el helper docx_a_html recibe una ruta)
        try:
            from .management.commands.importar_machotes import (
                clasificar_archivo,
                extraer_nombre_plantilla,
                docx_a_html,
                reemplazar_datos_con_marcadores,
            )

            contenido_bytes = archivo.read()
            with tempfile.NamedTemporaryFile(suffix='.docx', delete=False) as tmp:
                tmp.write(contenido_bytes)
                ruta_tmp = tmp.name
            try:
                html = docx_a_html(ruta_tmp)
            finally:
                try:
                    os.remove(ruta_tmp)
                except OSError:
                    pass

            html = reemplazar_datos_con_marcadores(html)
            clasificacion = clasificar_archivo(nombre_archivo)

            # Verificar si ya existe un machote con el mismo archivo de origen
            if Machote.objects.filter(archivo_origen=nombre_archivo).exists():
                messages.warning(request, f'Ya existe un machote importado de "{nombre_archivo}".')
                return redirect('machotes_catalogo')

            iconos = {
                'demanda': '⚡',
                'carta_finiquito': '📄',
                'convenio': '🤝',
                'solicitud': '📋',
                'citatorio': '📬',
                'otro': '📎',
            }

            machote = Machote.objects.create(
                nombre=extraer_nombre_plantilla(nombre_archivo),
                descripcion=f'Importado desde el navegador: {nombre_archivo}',
                categoria=clasificacion['categoria'],
                tipo_despido=clasificacion['tipo_despido'],
                jurisdiccion=clasificacion['jurisdiccion'],
                contenido_html=html,
                icono=iconos.get(clasificacion['categoria'], '📄'),
                activo=True,
                orden=0,
                archivo_origen=nombre_archivo,
            )

            messages.success(request, f'✅ Machote "{machote.nombre}" importado correctamente.')
            return redirect('machotes_catalogo')

        except Exception as e:
            logger.exception('Error importando machote desde navegador')
            messages.error(request, f'No se pudo importar el documento: {e}')
            return redirect('machote_importar_web')

    return render(request, 'expedientes/machotes_importar.html', {
        'ESTADO_COLORS': ESTADO_COLORS,
    })
