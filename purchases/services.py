"""Factura y libro de inventario se actualizan dentro de la misma transacción."""
from collections import Counter
from decimal import Decimal, ROUND_HALF_UP
from uuid import uuid4

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from inventory.availability import ensure_available, lock_items
from inventory.common import receive_common_stock
from inventory.models import StockRecord, StockRequest, StockRequestEvent
from inventory.services import _create_record

from .models import Allocation, Invoice, InvoiceEvent, InvoiceLine, ReferencePrice, Supplier

HEADER = ('supplier', 'number', 'issued_on', 'payment_status', 'payment_method', 'purchase_order')
MAX_QUANTITY = 2**63 - 1


@transaction.atomic
def record_reference_price(supplier, item, unit_price):
    Supplier.objects.select_for_update().get(pk=supplier.pk)
    price = ReferencePrice(supplier=supplier, item=item, unit_price=unit_price)
    price.full_clean()
    price.save()
    return price


def validate_lines(lines):
    for line in lines:
        allocations = line['allocations']
        if line.get('item') is None and line.get('new_item') is None and not line.get('description', '').strip():
            raise ValidationError('Describe el servicio de la línea.')
        if line.get('description') and (line.get('item') is not None or line.get('new_item') is not None):
            raise ValidationError('Una línea debe ser elemento o servicio.')
        if line.get('description') and allocations:
            raise ValidationError('Los servicios no se distribuyen entre proyectos.')
        if line['quantity'] <= 0 or line['quantity'] > MAX_QUANTITY or line['unit_price'] < 0 or line['unit_price'] > MAX_QUANTITY:
            raise ValidationError('Cantidad o precio fuera de rango.')
        if any(entry[1] <= 0 for entry in allocations) or sum(entry[1] for entry in allocations) > line['quantity']:
            raise ValidationError('La distribución por proyecto supera la cantidad de la línea o contiene cantidades inválidas.')


def save_lines(invoice, lines):
    for entry in lines:
        item = entry['item']
        if item is None and entry.get('new_item') is not None:
            item = entry['new_item'].save()
        line = InvoiceLine(invoice=invoice, item=item, description=entry.get('description', ''),
                           quantity=entry['quantity'], unit_price=entry['unit_price'])
        line.full_clean()
        line.save()
        allocations = []
        for assignment in entry['allocations']:
            project, quantity = assignment[:2]
            request = assignment[2] if len(assignment) > 2 else None
            if request and (request.project_id != project.pk or request.item_id != item.pk):
                raise ValidationError('La solicitud debe corresponder al proyecto y elemento de la línea.')
            allocations.append(Allocation(line=line, project=project, stock_request=request, quantity=quantity))
        Allocation.objects.bulk_create(allocations)


def snapshot(invoice):
    values = {name: getattr(invoice, name) for name in HEADER if name != 'supplier'}
    values.update(due_on=invoice.due_on, paid_on=invoice.paid_on,
                  transcribed_total=invoice.transcribed_total, net_total=invoice.net_total,
                  vat_total=invoice.vat_total, calculated_total=invoice.calculated_total)
    values.update(supplier_id=invoice.supplier_id, supplier=str(invoice.supplier), supplier_rut=invoice.supplier.rut,
                  received_at=invoice.received_at, cancelled_at=invoice.cancelled_at)
    values['lines'] = [
        {'item_id': line.item_id, 'item': str(line.item) if line.item_id else None,
         'description': line.description, 'quantity': line.quantity, 'unit_price': line.unit_price,
         'allocations': [{'project_id': row.project_id, 'project': str(row.project), 'quantity': row.quantity,
                          'request_id': row.stock_request_id, 'reserved_quantity': row.reserved_quantity}
                         for row in line.allocations.all()]}
        for line in invoice.lines.select_related('item').prefetch_related('allocations__project')
    ]
    return values


def linked_pending_quantity(request_id, *, exclude_invoice=None):
    rows = Allocation.objects.filter(stock_request_id=request_id, line__invoice__cancelled_at__isnull=True,
                                     line__invoice__received_at__isnull=True)
    if exclude_invoice:
        rows = rows.exclude(line__invoice_id=exclude_invoice)
    return sum(rows.values_list('quantity', flat=True))


def validate_purchase_links(invoice):
    linked = invoice.lines.filter(allocations__stock_request__isnull=False).values_list(
        'allocations__stock_request_id', flat=True).distinct()
    for request in StockRequest.objects.select_for_update().filter(pk__in=linked).order_by('pk'):
        if linked_pending_quantity(request.pk) > request.purchase_quantity:
            raise ValidationError(f'La compra vinculada supera lo que falta cubrir en la solicitud {request.pk}. '
                                  'Corrige la distribución antes de continuar.')


def release_invoice_reservations(invoice):
    lock_items(*invoice.lines.filter(item__isnull=False).values_list('item_id', flat=True))
    for allocation in Allocation.objects.filter(line__invoice=invoice, reserved_quantity__gt=0).order_by('pk'):
        request = StockRequest.objects.select_for_update().get(pk=allocation.stock_request_id)
        if request.allocated_quantity - allocation.reserved_quantity < request.delivered_quantity:
            raise ValidationError('La compra ya respalda entregas. Corrige estas antes de anular o reducir la factura.')
        before = {'allocated': request.allocated_quantity, 'cancelled': request.cancelled_quantity}
        request.allocated_quantity -= allocation.reserved_quantity
        request.full_clean()
        request.save(update_fields=['allocated_quantity'])
        StockRequestEvent.objects.create(request=request, action='purchase_release', before=before,
            after={'allocated': request.allocated_quantity, 'cancelled': request.cancelled_quantity},
            payload={'invoice_id': invoice.pk, 'allocation_id': allocation.pk})
        allocation.reserved_quantity = 0
        allocation.save(update_fields=['reserved_quantity'])


def reserve_invoice_allocations(invoice):
    lock_items(*invoice.lines.filter(item__isnull=False).values_list('item_id', flat=True))
    for allocation in Allocation.objects.filter(line__invoice=invoice, stock_request__isnull=False).select_related(
            'line').order_by('pk'):
        request = StockRequest.objects.select_for_update().get(pk=allocation.stock_request_id)
        if request.project_id != allocation.project_id or request.item_id != allocation.line.item_id:
            raise ValidationError('La solicitud vinculada ya no corresponde al proyecto y elemento comprados.')
        if allocation.quantity > request.purchase_quantity:
            raise ValidationError(f'La solicitud {request.pk} ya no admite las unidades compradas. '
                                  'Corrige la distribución antes de recibir.')
        before = {'allocated': request.allocated_quantity, 'cancelled': request.cancelled_quantity}
        request.allocated_quantity += allocation.quantity
        request.full_clean()
        request.save(update_fields=['allocated_quantity'])
        allocation.reserved_quantity = allocation.quantity
        allocation.save(update_fields=['reserved_quantity'])
        StockRequestEvent.objects.create(request=request, action='purchase_reserve', before=before,
            after={'allocated': request.allocated_quantity, 'cancelled': request.cancelled_quantity},
            payload={'invoice_id': invoice.pk, 'allocation_id': allocation.pk})


def quantities(invoice):
    totals = Counter()
    for item_id, quantity in invoice.lines.filter(item__isnull=False).values_list('item_id', 'quantity'):
        totals[item_id] += quantity
    if any(total > MAX_QUANTITY for total in totals.values()):
        raise ValidationError('La cantidad total de un elemento excede el máximo permitido.')
    return totals


def same_lines(invoice, entries):
    previous = list(invoice.lines.prefetch_related('allocations').order_by('pk'))
    if len(previous) != len(entries):
        return False
    for line, entry in zip(previous, entries):
        if entry.get('new_item') is not None or (line.item_id, line.description, line.quantity, line.unit_price) != (
                entry['item'].pk if entry['item'] else None, entry.get('description', ''), entry['quantity'], entry['unit_price']):
            return False
        old = sorted((row.project_id, row.quantity, row.stock_request_id or 0) for row in line.allocations.all())
        new = sorted((part[0].pk, part[1], part[2].pk if len(part) > 2 and part[2] else 0)
                     for part in entry['allocations'])
        if old != new:
            return False
    return True


def reconcile_receipts(invoice, desired, reason=''):
    movements = {
        record.position.item_id: record for record in invoice.movements.filter(voided_at__isnull=True)
        .select_related('position')
    }
    affected = {item_id for item_id in set(movements) | set(desired)
                if item_id not in movements or movements[item_id].quantity != desired.get(item_id, 0)}
    if not affected:
        return
    items = {item.pk: item for item in lock_items(*affected)}
    for item_id in sorted(affected):
        original = movements.get(item_id)
        quantity = desired.get(item_id, 0)
        if original:
            original.voided_at = timezone.now()
            original.void_reason = reason
            original.save(update_fields=['voided_at', 'void_reason'])
        if quantity:
            data = {'quantity': quantity, 'occurred_on': timezone.localdate(invoice.received_at),
                    'observation': '', 'submission_key': uuid4(), 'invoice': invoice}
            if original:
                _create_record(original.position, StockRecord.Operation.RECEIPT, data, replaces=original)
            else:
                receive_common_stock(items[item_id], data)
    try:
        ensure_available(*affected)
    except ValidationError as error:
        raise ValidationError(
            'El ajuste dejaría stock insuficiente para cubrir solicitudes o entregas existentes. '
            'La factura y el inventario se conservaron.'
        ) from error


def save_header(invoice, data):
    for name in HEADER:
        setattr(invoice, name, data.get(name, '') if name == 'payment_method' else data[name])
    invoice.full_clean()
    invoice.save()


def recalculate(invoice):
    lines = list(invoice.lines.all())
    if not lines:
        invoice.net_total = invoice.vat_total = invoice.calculated_total = None
    else:
        net = sum(line.net_total for line in lines)
        vat = int((Decimal(net) * Decimal('0.19')).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
        if net + vat > MAX_QUANTITY:
            raise ValidationError('El total calculado excede el máximo permitido.')
        invoice.net_total, invoice.vat_total, invoice.calculated_total = net, vat, net + vat
    invoice.save(update_fields=['net_total', 'vat_total', 'calculated_total'])


def check_revision(invoice, revision):
    if revision != invoice.revision:
        raise ValidationError('La factura cambió desde que abriste el formulario. Vuelve al detalle y ábrelo nuevamente.')


@transaction.atomic
def save_invoice(data, lines=None, *, invoice_id=None, reason='', revision=None):
    if lines is not None:
        validate_lines(lines)
    if invoice_id is None:
        invoice = Invoice()
    else:
        invoice = Invoice.objects.select_for_update().get(pk=invoice_id)
        check_revision(invoice, revision)
        reason = reason.strip()
        if invoice.cancelled_at or not reason:
            raise ValidationError('La corrección requiere una factura vigente y un motivo.')
        InvoiceEvent.objects.create(invoice=invoice, action=InvoiceEvent.Action.CORRECT,
                                    reason=reason, before=snapshot(invoice))
        invoice.revision += 1
    # Serialize supplier/number validation with other invoice writes for this supplier.
    Supplier.objects.select_for_update().get(pk=data['supplier'].pk)
    save_header(invoice, data)
    replace_lines = lines is not None and (invoice_id is None or not same_lines(invoice, lines))
    had_linked_reservation = (invoice.received_at is not None and
        Allocation.objects.filter(line__invoice=invoice, reserved_quantity__gt=0).exists())
    if invoice_id is not None and replace_lines:
        if invoice.received_at:
            release_invoice_reservations(invoice)
        invoice.lines.all().delete()
    if replace_lines:
        save_lines(invoice, lines)
        recalculate(invoice)
        if invoice.received_at:
            reconcile_receipts(invoice, quantities(invoice), reason)
            if had_linked_reservation:
                reserve_invoice_allocations(invoice)
        else:
            validate_purchase_links(invoice)
    return invoice


@transaction.atomic
def save_invoice_lines(invoice_id, lines, revision):
    validate_lines(lines)
    invoice = Invoice.objects.select_for_update().get(pk=invoice_id)
    check_revision(invoice, revision)
    if invoice.cancelled_at or invoice.received_at:
        raise ValidationError('Las líneas recibidas solo pueden modificarse mediante Corregir con motivo.')
    InvoiceEvent.objects.create(invoice=invoice, action=InvoiceEvent.Action.CORRECT,
                                reason='Gestión de líneas antes de recepción', before=snapshot(invoice))
    invoice.lines.all().delete()
    save_lines(invoice, lines)
    recalculate(invoice)
    validate_purchase_links(invoice)
    invoice.revision += 1
    invoice.save(update_fields=['revision'])
    return invoice


@transaction.atomic
def receive_invoice(invoice_id, revision=None):
    invoice = Invoice.objects.select_for_update().get(pk=invoice_id)
    if invoice.cancelled_at:
        raise ValidationError('La factura está anulada.')
    if invoice.received_at:
        return invoice
    if revision is not None:
        check_revision(invoice, revision)
    desired = quantities(invoice)
    if not desired:
        raise ValidationError('La factura debe tener al menos una línea de elemento para recibirse.')
    invoice.received_at = timezone.now()
    reconcile_receipts(invoice, desired)
    reserve_invoice_allocations(invoice)
    ensure_available(*desired)
    invoice.revision += 1
    invoice.save(update_fields=['received_at', 'revision'])
    return invoice


@transaction.atomic
def cancel_invoice(invoice_id, reason, revision):
    invoice = Invoice.objects.select_for_update().get(pk=invoice_id)
    if invoice.cancelled_at:
        return invoice
    check_revision(invoice, revision)
    reason = reason.strip()
    if not reason:
        raise ValidationError('Escribe el motivo de la anulación.')
    InvoiceEvent.objects.create(invoice=invoice, action=InvoiceEvent.Action.CANCEL,
                                reason=reason, before=snapshot(invoice))
    if invoice.received_at:
        release_invoice_reservations(invoice)
        reconcile_receipts(invoice, {}, reason)
    invoice.cancelled_at = timezone.now()
    invoice.revision += 1
    invoice.save(update_fields=['cancelled_at', 'revision'])
    return invoice


@transaction.atomic
def mark_paid(invoice_id, revision):
    invoice = Invoice.objects.select_for_update().get(pk=invoice_id)
    check_revision(invoice, revision)
    if invoice.cancelled_at or invoice.payment_status != Invoice.Payment.PENDING:
        raise ValidationError('La factura debe estar pendiente y vigente.')
    InvoiceEvent.objects.create(invoice=invoice, action=InvoiceEvent.Action.PAYMENT,
                                before=snapshot(invoice))
    invoice.payment_status = Invoice.Payment.PAID
    invoice.revision += 1
    invoice.save(update_fields=['payment_status', 'revision'])
    return invoice
