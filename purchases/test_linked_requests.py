import uuid
from datetime import date

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from catalog.models import Item
from inventory.availability import available_quantity
from inventory.common import receive_common_stock
from inventory.request_services import create_request, deliver_request, edit_request
from projects.models import Project
from .models import Invoice, Supplier
from .services import cancel_invoice, mark_paid, receive_invoice, save_invoice, save_invoice_lines


class LinkedPurchaseTests(TestCase):
    def setUp(self):
        self.north = Project.objects.create(name='Norte')
        self.south = Project.objects.create(name='Sur')
        self.item = Item.objects.create(name='Casco')
        self.supplier = Supplier.objects.create(name='Proveedor', rut='1-9')
        self.invoice = Invoice.objects.create(supplier=self.supplier, number='F-1', issued_on=date(2026, 11, 28))

    def data(self, quantity, **extra):
        return {'quantity': quantity, 'occurred_on': date(2026, 11, 28), 'observation': '',
                'submission_key': uuid.uuid4(), **extra}

    def line(self, quantity, allocations):
        return {'item': self.item, 'new_item': None, 'description': '', 'quantity': quantity,
                'unit_price': 100, 'allocations': allocations}

    def test_receive_reserves_linked_request_once_without_delivery(self):
        receive_common_stock(self.item, self.data(4))
        request = create_request(self.north, self.item, self.data(10))
        self.assertEqual(request.purchase_quantity, 6)
        save_invoice_lines(self.invoice.pk, [self.line(6, [(self.north, 6, request)])], 0)
        self.assertEqual(available_quantity(self.item.pk), 0)
        mark_paid(self.invoice.pk, 1)
        request.refresh_from_db()
        self.assertEqual(request.delivered_quantity, 0)
        self.assertEqual(request.purchase_quantity, 6)
        receive_invoice(self.invoice.pk, 2)
        receive_invoice(self.invoice.pk, 2)
        request.refresh_from_db()
        self.assertEqual((request.purchase_quantity, request.allocated_quantity, request.delivered_quantity), (0, 10, 0))
        self.assertEqual(available_quantity(self.item.pk), 0)
        deliver_request(request, self.data(10, worker_full_name='Ana Pérez'))
        request.refresh_from_db()
        self.assertEqual(request.delivered_quantity, 10)
        self.assertEqual(available_quantity(self.item.pk), 0)

    def test_multiple_requests_and_unassigned_units(self):
        first = create_request(self.north, self.item, self.data(3))
        second = create_request(self.south, self.item, self.data(2))
        save_invoice_lines(self.invoice.pk, [self.line(7, [(self.north, 3, first), (self.south, 2, second)])], 0)
        receive_invoice(self.invoice.pk, 1)
        first.refresh_from_db(); second.refresh_from_db()
        self.assertEqual((first.allocated_quantity, second.allocated_quantity, available_quantity(self.item.pk)), (3, 2, 2))

    def test_conflicting_reduction_and_cancel_after_delivery(self):
        request = create_request(self.north, self.item, self.data(4))
        save_invoice_lines(self.invoice.pk, [self.line(4, [(self.north, 4, request)])], 0)
        with self.assertRaises(ValidationError):
            edit_request(request, self.data(0, total_quantity=3, reason='Cambio'))
        receive_invoice(self.invoice.pk, 1)
        deliver_request(request, self.data(4, worker_full_name='Ana Pérez'))
        with self.assertRaises(ValidationError):
            cancel_invoice(self.invoice.pk, 'Anular', 2)

    def test_request_context_and_project_amount(self):
        request = create_request(self.north, self.item, self.data(5))
        response = self.client.get(reverse('purchases:lines', args=[self.invoice.pk]), {'request': request.pk})
        self.assertContains(response, 'Solicitud')
        self.assertContains(response, '5')
        save_invoice_lines(self.invoice.pk, [self.line(7, [(self.north, 5, request)])], 0)
        data = self.client.get(reverse('projects:purchases-data', args=[self.north.pk])).json()
        self.assertEqual(data['data'][0]['net'], '500')
        self.assertEqual(data['data'][0]['quantity'], '5')
        self.assertEqual(self.invoice.lines.first().unassigned, 2)
        self.assertContains(self.client.get(reverse('projects:purchases', args=[self.north.pk])), 'Compras del proyecto')
        cancel_invoice(self.invoice.pk, 'Compra cancelada', 1)
        cancelled = self.client.get(reverse('projects:purchases-data', args=[self.north.pk])).json()
        self.assertEqual(cancelled['data'][0]['receipt'], 'Anulada')

    def test_cancel_releases_unused_reservation_and_stock(self):
        request = create_request(self.north, self.item, self.data(3))
        save_invoice_lines(self.invoice.pk, [self.line(3, [(self.north, 3, request)])], 0)
        receive_invoice(self.invoice.pk, 1)
        cancel_invoice(self.invoice.pk, 'Error', 2)
        request.refresh_from_db()
        self.assertEqual((request.allocated_quantity, request.purchase_quantity, available_quantity(self.item.pk)), (0, 3, 0))

    def test_same_project_two_requests_can_be_linked_separately(self):
        first = create_request(self.north, self.item, self.data(2))
        second = create_request(self.north, self.item, self.data(3))
        save_invoice_lines(self.invoice.pk, [self.line(5, [(self.north, 2, first), (self.north, 3, second)])], 0)
        receive_invoice(self.invoice.pk, 1)
        first.refresh_from_db(); second.refresh_from_db()
        self.assertEqual((first.allocated_quantity, second.allocated_quantity), (2, 3))

    def test_header_correction_keeps_reservation_after_delivery(self):
        request = create_request(self.north, self.item, self.data(2))
        lines = [self.line(2, [(self.north, 2, request)])]
        save_invoice_lines(self.invoice.pk, lines, 0)
        receive_invoice(self.invoice.pk, 1)
        deliver_request(request, self.data(2, worker_full_name='Ana Pérez'))
        self.invoice.refresh_from_db()
        save_invoice({'supplier': self.supplier, 'number': self.invoice.number, 'issued_on': self.invoice.issued_on,
                      'payment_status': self.invoice.payment_status, 'payment_method': '', 'purchase_order': 'OC-1'},
                     lines, invoice_id=self.invoice.pk, reason='Corregir orden', revision=2)
        request.refresh_from_db()
        self.assertEqual((request.allocated_quantity, request.delivered_quantity), (2, 2))

    def test_save_and_receive_action_is_explicit_and_atomic(self):
        request = create_request(self.north, self.item, self.data(2))
        url = reverse('purchases:lines', args=[self.invoice.pk])
        payload = {'revision': '0', 'lines-TOTAL_FORMS': '1', 'lines-INITIAL_FORMS': '0',
            'lines-MIN_NUM_FORMS': '0', 'lines-MAX_NUM_FORMS': '1000', 'lines-0-type': 'item',
            'lines-0-item': str(self.item.pk), 'lines-0-quantity': '2', 'lines-0-unit_price': '100',
            'lines-0-allocations-TOTAL_FORMS': '1', 'lines-0-allocations-INITIAL_FORMS': '0',
            'lines-0-allocations-MIN_NUM_FORMS': '0', 'lines-0-allocations-MAX_NUM_FORMS': '1000',
            'lines-0-allocations-0-project': str(self.north.pk),
            'lines-0-allocations-0-stock_request': str(request.pk),
            'lines-0-allocations-0-quantity': '2'}
        self.assertEqual(self.client.post(url, {**payload, 'submit_action': 'save'}).status_code, 302)
        request.refresh_from_db(); self.invoice.refresh_from_db()
        self.assertIsNone(self.invoice.received_at)
        self.assertEqual(request.allocated_quantity, 0)
        self.assertEqual(self.invoice.lines.first().allocations.first().stock_request_id, request.pk)
        self.assertEqual(self.client.post(url, {**payload, 'revision': '1', 'lines-INITIAL_FORMS': '1',
            'lines-0-allocations-INITIAL_FORMS': '1',
            'submit_action': 'receive'}).status_code, 302)
        request.refresh_from_db(); self.invoice.refresh_from_db()
        self.assertIsNotNone(self.invoice.received_at)
        self.assertEqual(self.invoice.lines.first().allocations.first().stock_request_id, request.pk)
        self.assertEqual(request.allocated_quantity, 2)

    def test_received_invoice_correction_adjusts_linked_reservation(self):
        request = create_request(self.north, self.item, self.data(3))
        save_invoice_lines(self.invoice.pk, [self.line(3, [(self.north, 3, request)])], 0)
        receive_invoice(self.invoice.pk, 1)
        save_invoice({'supplier': self.supplier, 'number': self.invoice.number, 'issued_on': self.invoice.issued_on,
                      'payment_status': self.invoice.payment_status, 'payment_method': '', 'purchase_order': ''},
                     [self.line(2, [(self.north, 2, request)])], invoice_id=self.invoice.pk,
                     reason='Cantidad correcta', revision=2)
        request.refresh_from_db()
        self.assertEqual((request.allocated_quantity, request.purchase_quantity, available_quantity(self.item.pk)),
                         (2, 1, 0))

    def test_historical_received_allocation_can_be_identified_without_reserving_again(self):
        request = create_request(self.north, self.item, self.data(2))
        save_invoice_lines(self.invoice.pk, [self.line(2, [(self.north, 2)])], 0)
        receive_invoice(self.invoice.pk, 1)
        save_invoice({'supplier': self.supplier, 'number': self.invoice.number, 'issued_on': self.invoice.issued_on,
                      'payment_status': self.invoice.payment_status, 'payment_method': '', 'purchase_order': ''},
                     [self.line(2, [(self.north, 2, request)])], invoice_id=self.invoice.pk,
                     reason='Identificar solicitud histórica', revision=2)
        request.refresh_from_db()
        self.assertEqual(request.allocated_quantity, 0)
        self.assertEqual(available_quantity(self.item.pk), 2)
        self.assertEqual(self.invoice.lines.first().allocations.first().stock_request_id, request.pk)

    def test_edit_total_increase_and_reduction_preserve_delivered_floor(self):
        receive_common_stock(self.item, self.data(4))
        request = create_request(self.north, self.item, self.data(10))
        edit_request(request, self.data(0, total_quantity=12))
        request.refresh_from_db()
        self.assertEqual((request.allocated_quantity, request.purchase_quantity), (4, 8))
        receive_common_stock(self.item, self.data(2))
        edit_request(request, self.data(0, total_quantity=14))
        request.refresh_from_db()
        self.assertEqual((request.allocated_quantity, request.purchase_quantity), (6, 8))
        edit_request(request, self.data(0, total_quantity=5, reason='Cambio de pedido'))
        request.refresh_from_db()
        self.assertEqual((request.quantity - request.cancelled_quantity, request.allocated_quantity), (5, 5))
        self.assertEqual(available_quantity(self.item.pk), 1)
