"""Project requests, partial reservation and actual deliveries; atomic and idempotent."""
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from .availability import available_quantity, ensure_available, lock_items
from .models import StockPosition, StockRecord, StockRequest, StockRequestEvent


def _snapshot(request):
    return {'allocated': request.allocated_quantity, 'cancelled': request.cancelled_quantity}


def _repeat_event(request, action, data, payload):
    event = StockRequestEvent.objects.filter(submission_key=data['submission_key']).first()
    if event:
        if event.request_id != request.pk or event.action != action or event.payload != payload:
            raise ValidationError('Este formulario ya se utilizó con otros datos. Vuelve a abrirlo.')
        return True
    return False


@transaction.atomic
def create_request(project, item, data):
    lock_items(item.pk)
    existing = StockRequest.objects.filter(submission_key=data['submission_key']).first()
    if existing:
        if (existing.project_id, existing.item_id, existing.quantity, existing.observation) != (
                project.pk, item.pk, data['quantity'], data['observation']):
            raise ValidationError('Este formulario ya se utilizó con otros datos. Vuelve a abrirlo.')
        return existing
    request = StockRequest(project=project, item=item, quantity=data['quantity'], occurred_on=timezone.localdate(),
                           observation=data['observation'], submission_key=data['submission_key'])
    request.allocated_quantity = min(request.quantity, max(0, available_quantity(item.pk)))
    request.full_clean()
    request.save()
    StockRequestEvent.objects.create(request=request, action='created', after=_snapshot(request))
    ensure_available(item.pk)
    return request


@transaction.atomic
def reserve_more(request, data):
    from purchases.services import linked_pending_quantity
    lock_items(request.item_id)
    request = StockRequest.objects.select_for_update().get(pk=request.pk)
    payload = data.get('edit_payload', {'reserve_quantity': data.get('reserve_quantity')})
    if _repeat_event(request, 'reserved', data, payload):
        return request
    maximum = min(max(0, request.purchase_quantity - linked_pending_quantity(request.pk)),
                  max(0, available_quantity(request.item_id)))
    amount = data.get('reserve_quantity') or maximum
    if amount > maximum:
        raise ValidationError({'reserve_quantity': 'La cantidad supera el stock disponible o la necesidad de compra de esta solicitud.'})
    if amount <= 0:
        raise ValidationError('No hay unidades disponibles para ampliar esta reserva.')
    before = _snapshot(request)
    request.allocated_quantity += amount
    request.full_clean()
    request.save(update_fields=['allocated_quantity'])
    StockRequestEvent.objects.create(request=request, action='reserved', before=before, after=_snapshot(request),
                                    payload=payload, submission_key=data['submission_key'])
    ensure_available(request.item_id)
    return request


@transaction.atomic
def reduce_request(request, data):
    from purchases.models import Allocation
    from purchases.services import linked_pending_quantity
    lock_items(request.item_id)
    request = StockRequest.objects.select_for_update().get(pk=request.pk)
    target = data['pending_quantity']
    reason = data.get('reason', '').strip()
    payload = data.get('edit_payload', {'pending_quantity': target, 'reason': reason})
    if _repeat_event(request, 'reduced', data, payload):
        return request
    if not reason:
        raise ValidationError({'reason': 'Escribe el motivo de la reducción o cancelación.'})
    if target < 0 or target >= request.pending_quantity:
        raise ValidationError({'pending_quantity': 'Indica una cantidad menor que el pendiente actual, incluido cero para cancelarlo.'})
    before = _snapshot(request)
    delivered = request.delivered_quantity
    request.cancelled_quantity = request.quantity - delivered - target
    # User rule: preserve reservations; reduce the uncovered purchase need first.
    request.allocated_quantity = delivered + min(request.reserved_quantity, target)
    if linked_pending_quantity(request.pk) > request.purchase_quantity:
        raise ValidationError('Hay compras pendientes vinculadas. Corrige su distribución antes de reducir la solicitud.')
    invoice_reserved = Allocation.objects.filter(stock_request=request,
        line__invoice__cancelled_at__isnull=True).aggregate(total=Sum('reserved_quantity'))['total'] or 0
    if request.allocated_quantity < invoice_reserved:
        raise ValidationError('Hay compras recibidas vinculadas. Corrige su distribución antes de liberar esa reserva.')
    request.full_clean()
    request.save(update_fields=['allocated_quantity', 'cancelled_quantity'])
    StockRequestEvent.objects.create(request=request, action='reduced', before=before, after=_snapshot(request),
                                    payload=payload, reason=reason, submission_key=data['submission_key'])
    ensure_available(request.item_id)
    return request


@transaction.atomic
def edit_request(request, data):
    """Change the effective total without losing delivered units or linked purchases."""
    from purchases.models import Allocation
    from purchases.services import linked_pending_quantity
    lock_items(request.item_id)
    request = StockRequest.objects.select_for_update().get(pk=request.pk)
    target = data['total_quantity']
    reason = data.get('reason', '').strip()
    payload = {'total_quantity': target, 'reason': reason}
    if _repeat_event(request, 'edited', data, payload):
        return request
    current = request.quantity - request.cancelled_quantity
    delivered = request.delivered_quantity
    if target < delivered:
        raise ValidationError({'total_quantity': 'No puedes reducir el total por debajo de lo entregado.'})
    if target == current:
        raise ValidationError('Indica una cantidad diferente.')
    if target < current and not reason:
        raise ValidationError({'reason': 'Escribe el motivo de la reducción o cancelación.'})
    invoice_reserved = Allocation.objects.filter(stock_request=request,
        line__invoice__cancelled_at__isnull=True).aggregate(total=Sum('reserved_quantity'))['total'] or 0
    reserved_floor = max(delivered, invoice_reserved)
    new_allocated = request.allocated_quantity
    if target < current:
        new_allocated = min(new_allocated, max(target, reserved_floor))
    elif target > current:
        new_allocated += min(target - current, max(0, available_quantity(request.item_id)))
    if target < new_allocated:
        raise ValidationError({'total_quantity': 'La cantidad ya está respaldada por compras recibidas. Corrige la vinculación primero.'})
    if linked_pending_quantity(request.pk) > target - new_allocated:
        raise ValidationError({'total_quantity': 'Hay compras pendientes vinculadas que exceden el nuevo faltante. Corrige su distribución primero.'})
    before = {'quantity': request.quantity, **_snapshot(request)}
    request.quantity = max(request.quantity, target)
    request.cancelled_quantity = request.quantity - target
    request.allocated_quantity = new_allocated
    request.full_clean()
    request.save(update_fields=['quantity', 'cancelled_quantity', 'allocated_quantity'])
    StockRequestEvent.objects.create(request=request, action='edited', before=before,
        after={'quantity': request.quantity, **_snapshot(request)}, reason=reason,
        payload=payload, submission_key=data['submission_key'])
    ensure_available(request.item_id)
    return request


@transaction.atomic
def deliver_request(request, data):
    from .services import _create_record, _repeated_submission
    lock_items(request.item_id)
    request = StockRequest.objects.select_for_update().get(pk=request.pk)
    position, _ = StockPosition.objects.get_or_create(item=request.item, project=None)
    position = StockPosition.objects.select_for_update().get(pk=position.pk)
    values = {**data, 'stock_request': request}
    repeated = _repeated_submission(position, StockRecord.Operation.DELIVERY, values)
    if repeated:
        return repeated
    if data['quantity'] <= 0 or data['quantity'] > request.reserved_quantity:
        raise ValidationError({'quantity': 'La cantidad supera las unidades reservadas pendientes de entrega.'})
    record = _create_record(position, StockRecord.Operation.DELIVERY, values)
    ensure_available(request.item_id)
    return record


@transaction.atomic
def correct_request_delivery(project, original, data):
    from .services import _create_record, _repeated_submission
    destination = data['destination_request']
    lock_items(original.position.item_id, destination.item_id)
    requests = {request.pk: request for request in StockRequest.objects.select_for_update().filter(
        pk__in=[original.stock_request_id, destination.pk]).order_by('pk')}
    destination = requests[destination.pk]
    position, _ = StockPosition.objects.get_or_create(project=None, item_id=destination.item_id)
    position = StockPosition.objects.select_for_update().get(pk=position.pk)
    original.refresh_from_db()
    values = {**data, 'stock_request': destination}
    repeated = _repeated_submission(position, StockRecord.Operation.DELIVERY, values, replaces=original)
    if repeated:
        return repeated
    if original.voided_at is not None:
        raise ValidationError('Este registro ya no está vigente. Abre su reemplazo o su historial.')
    reason = data.get('reason', '').strip()
    if not reason:
        raise ValidationError({'reason': 'Escribe el motivo de la corrección.'})
    original.voided_at = timezone.now()
    original.void_reason = reason
    original.save(update_fields=['voided_at', 'void_reason'])
    if data['quantity'] <= 0 or data['quantity'] > destination.reserved_quantity:
        raise ValidationError({'quantity': 'La solicitud de destino no tiene cantidad reservada pendiente suficiente.'})
    result = _create_record(position, StockRecord.Operation.DELIVERY, values, replaces=original)
    ensure_available(original.position.item_id, destination.item_id)
    return result
