"""Transações e projeção dos pagamentos registrados em notas fiscais."""
from decimal import Decimal
from datetime import timedelta
import hashlib
import json
import logging
from functools import wraps

from django.db import transaction, DatabaseError, IntegrityError, OperationalError, connection
from django.http import JsonResponse
from django.utils import timezone
from django.db.models import Sum, Max, F, Q, FileField
from django.contrib.contenttypes.models import ContentType

from .models import NF, ChaveIdempotencia, RegistroAuditoria


def audit_nf_deletion(user, nf):
    # O trigger registra a exclusão na mesma transação; evita duas fontes.
    nf._audit_user = user


def claim_once(key, lifetime_seconds):
    """Unicidade compartilhada pelos workers e independente do cache local."""
    return claim_keys([key], lifetime_seconds)


def claim_keys(keys, lifetime_seconds):
    if not keys:
        return True
    now = timezone.now()
    try:
        with transaction.atomic():
            ChaveIdempotencia.objects.filter(expira_em__lte=now).delete()
            for key in keys:
                ChaveIdempotencia.objects.create(
                    chave=hashlib.sha256(key.encode("utf-8")).hexdigest(),
                    expira_em=now + timedelta(seconds=lifetime_seconds),
                )
    except IntegrityError:
        return False
    return True


def claim_nf_submission(nf):
    """Bloqueia o reenvio fiscal concorrente na mesma participação.

    A janela é a mesma do reenvio legado. Os campos de identidade são os da
    conferência de possíveis duplicidades, sem criar unicidade fiscal global.
    """
    from .payment_queries import cents

    scope = (nf.contrato.empresa_terceira_id, nf.bm_id, nf.parcela_paga, nf.tipo_documento)
    identities = []
    if nf.chave_acesso:
        identities.append((scope, 'chave', nf.chave_acesso))
    if nf.numero_nf:
        identities.append((scope, 'numero', nf.numero_nf, nf.serie, nf.data_emissao, cents(nf.valor_pago)))
    return claim_keys(["nf-concorrente:" + json.dumps(identity, default=str) for identity in identities], 10)


def locked_action(model, key="pk",*,sqlite_immediate=False, sqlite_conflict=False):
    def decorate(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if request.method != "POST":
                return view(request, *args, **kwargs)
            def begin(execute,sql,params,many,context):
                if sqlite_immediate and connection.vendor=='sqlite' and sql.strip().upper()=='BEGIN':sql='BEGIN IMMEDIATE'
                return execute(sql,params,many,context)
            try:
                with connection.execute_wrapper(begin),transaction.atomic():
                    if sqlite_immediate and connection.vendor=='sqlite':
                        field=model._meta.pk.attname
                        model.objects.filter(pk=kwargs[key]).update(**{field:F(field)})
                    # Em SQLite select_for_update não oferece lock de linha; as
                    # constraints continuam sendo a defesa contra duplicação.
                    model.objects.select_for_update().filter(pk=kwargs[key]).first()
                    return view(request, *args, **kwargs)
            except OperationalError as error:
                code = getattr(error.__cause__, 'sqlite_errorname', '') or ''
                if sqlite_conflict and connection.vendor == 'sqlite' and code.startswith(('SQLITE_BUSY', 'SQLITE_LOCKED')):
                    return JsonResponse({'success': False, 'error':
                        'Há outra operação em andamento. Confira se a NF foi registrada e reabra o formulário antes de tentar novamente.'}, status=409)
                raise
        return wrapped
    return decorate


def save_created_nf(request, nf):
    from .payment_services import save_record

    fresh = [field.name for field in nf._meta.fields if isinstance(field, FileField)
             and getattr(nf, field.name) and not getattr(nf, field.name)._committed]
    save_record(nf)
    request._nf_created_uploads = [getattr(nf, name) for name in fresh]


def locked_nf_creation(model, key):
    """Transação de cadastro e limpeza dos novos uploads após rollback."""
    def decorate(view):
        locked = locked_action(model, key, sqlite_immediate=True, sqlite_conflict=True)(view)

        @wraps(view)
        def wrapped(request, *args, **kwargs):
            request._nf_created_uploads = []
            try:
                response = locked(request, *args, **kwargs)
                if response.status_code < 400:
                    return response
            except Exception:
                discard_unreferenced_nf_uploads(request._nf_created_uploads)
                raise
            discard_unreferenced_nf_uploads(request._nf_created_uploads)
            return response
        return wrapped
    return decorate


def discard_unreferenced_nf_uploads(files):
    for file in files:
        try:
            # Se o resultado do commit for incerto, preserve qualquer arquivo
            # ainda referenciado. Uma nova consulta falha fecha a limpeza.
            referenced = NF.objects.filter(Q(arquivo_nf=file.name) | Q(comprovante_pagamento=file.name)).exists()
            if not referenced:
                file.close()
                file.storage.delete(file.name)
        except (DatabaseError, OSError):
            logging.getLogger(__name__).warning('Não foi possível conferir a limpeza de um novo anexo fiscal.')


def lock_payment_origin(origin):
    if origin:
        type(origin).objects.select_for_update().get(pk=origin.pk)


def sync_paid_total(origin):
    if origin is None:
        return
    lookup = {"evento": origin} if origin._meta.model_name == "evento" else {"os": origin}
    from .models import PagamentoNF
    from .payment_queries import signed_cents,money,invoice_annotations
    moves=PagamentoNF.objects.filter(**{'nf__'+key:value for key,value in lookup.items()})
    origin.valor_pago=money(moves.aggregate(total=Sum(signed_cents(),default=0))['total'])
    from django.db.models import OuterRef,Subquery,BigIntegerField,F
    from django.db.models.functions import Coalesce
    reversed_moves=PagamentoNF.objects.filter(referencia_estorno_id=OuterRef('pk')).order_by().values('referencia_estorno_id').annotate(total=Sum('centavos')).values('total')
    originals=moves.filter(tipo='pagamento').annotate(reversed_cents=Coalesce(Subquery(reversed_moves,output_field=BigIntegerField()),0)).filter(centavos__gt=F('reversed_cents'))
    origin.data_pagamento=originals.aggregate(last=Max('data_pagamento'))['last'] if origin.valor_pago else None
    latest_paid = invoice_annotations(NF.objects.filter(**lookup)).filter(ledger_paid_cents__gt=0).order_by("-data_pagamento", "-pk").first()
    note_field = "justificativa" if origin._meta.model_name == "evento" else "observacao"
    setattr(origin, note_field, latest_paid.observacao if latest_paid else None)
    origin.save(update_fields=["valor_pago", "data_pagamento", note_field])
