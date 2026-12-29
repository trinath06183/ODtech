from django.conf import settings
from decimal import Decimal
from django.db import models
from core.models import TimeStampedModel
from core.utils import money
from contacts.models import Contact
from inventory.models import Product
from django.utils import timezone

CURRENCY_CHOICES = [
    ('INR', 'INR (₹) - Indian Rupee'),
    ('USD', 'USD ($) - US Dollar'),
    ('EUR', 'EUR (€) - Euro'),
    ('GBP', 'GBP (£) - British Pound'),
    ('AED', 'AED (د.إ) - UAE Dirham'),
    ('SAR', 'SAR (ر.س) - Saudi Riyal'),
    ('CAD', 'CAD (CA$) - Canadian Dollar'),
    ('AUD', 'AUD (A$) - Australian Dollar'),
    ('SGD', 'SGD (S$) - Singapore Dollar'),
    ('JPY', 'JPY (¥) - Japanese Yen'),
]

CURRENCY_SYMBOLS = {
    'INR': '₹',
    'USD': '$',
    'EUR': '€',
    'GBP': '£',
    'AED': 'AED',
    'SAR': 'SAR',
    'CAD': 'CA$',
    'AUD': 'A$',
    'SGD': 'S$',
    'JPY': '¥',
}

CURRENCY_WORDS = {
    'INR': ('Rupees', 'Paise'),
    'USD': ('Dollars', 'Cents'),
    'EUR': ('Euros', 'Cents'),
    'GBP': ('Pounds', 'Pence'),
    'AED': ('Dirhams', 'Fils'),
    'SAR': ('Riyals', 'Halalas'),
    'CAD': ('Dollars', 'Cents'),
    'AUD': ('Dollars', 'Cents'),
    'SGD': ('Dollars', 'Cents'),
    'JPY': ('Yen', 'Sen'),
}

class Document(TimeStampedModel):
    CURRENCY_CHOICES = CURRENCY_CHOICES
    CURRENCY_SYMBOLS = CURRENCY_SYMBOLS
    CURRENCY_WORDS = CURRENCY_WORDS

    DOCUMENT_TYPES = (
        ('QTN', 'Quotation'),
        ('INV', 'Invoice'),
        ('PRO', 'Proforma Invoice'),
        ('CHL', 'Delivery Challan'),
        ('PO', 'Purchase Order'),
        ('CRN', 'Credit Note'),
        ('DBN', 'Debit Note'),
    )
    STATUS_CHOICES = (
        ('Draft', 'Draft'),
        ('Approved', 'Approved'),
        ('Cancelled', 'Cancelled'),
    )
    
    type = models.CharField(max_length=10, choices=DOCUMENT_TYPES)
    currency = models.CharField(max_length=10, default='INR', choices=CURRENCY_CHOICES, verbose_name="Currency")
    exchange_rate = models.DecimalField(max_digits=12, decimal_places=4, default=Decimal('1.0000'), verbose_name="Exchange Rate to INR")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='Draft')
    number = models.CharField(max_length=50, unique=True)
    date = models.DateField(default=timezone.now)
    contact = models.ForeignKey(Contact, on_delete=models.CASCADE, related_name='documents')
    
    # Industrial & Transporter Fields (Optional)
    project_name = models.CharField(max_length=255, blank=True, null=True)
    site_address = models.TextField(blank=True, null=True)
    eway_bill = models.CharField(max_length=100, blank=True, null=True, verbose_name="E-Way Bill No.")
    eway_bill_date = models.DateField(blank=True, null=True, verbose_name="E-Way Bill Date")
    eway_bill_file = models.FileField(upload_to='eway_bills/', blank=True, null=True, verbose_name="E-Way Bill File")
    eway_bill_not_required = models.BooleanField(default=False, verbose_name="E-Way Bill Not Required")
    po_reference_number = models.CharField(max_length=100, blank=True, null=True, verbose_name="PO Reference Number")
    po_date = models.DateField(blank=True, null=True, verbose_name="PO Reference Date")
    place_of_supply = models.CharField(max_length=100, default='21-Odisha', blank=True, null=True, verbose_name="Place of Supply")
    quotation_asked_by = models.CharField(max_length=255, blank=True, null=True, verbose_name="Quotation Asked By")
    source_document = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True, related_name='converted_documents')
    
    # Credit Note (CRN) & Debit Note (DBN) Reference Fields
    original_invoice_number = models.CharField(max_length=100, blank=True, null=True, verbose_name="Original Invoice Number", help_text="Reference Invoice Number for Credit Note or Debit Note")
    original_invoice_date = models.DateField(blank=True, null=True, verbose_name="Original Invoice Date", help_text="Reference Invoice Date for Credit Note or Debit Note")
    note_reason = models.CharField(max_length=150, blank=True, null=True, verbose_name="Note Reason", help_text="Reason for Credit Note / Debit Note")
    is_adjusted = models.BooleanField(default=False, verbose_name="Is Fully Adjusted", help_text="True if this Credit/Debit note has been fully applied/adjusted")
    adjusted_amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'), verbose_name="Adjusted Amount")
    
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='created_documents',
        verbose_name='Created By',
    )
    
    # Transporter & Courier Details
    transporter_details = models.CharField(max_length=255, blank=True, null=True, default='Local Transportation', verbose_name="Transporter Details")
    vehicle_number = models.CharField(max_length=100, blank=True, null=True, verbose_name="Transporter Vehicle No.")
    transport_doc_no = models.CharField(max_length=100, blank=True, null=True, verbose_name="Transporter Doc No.")
    transport_doc_date = models.DateField(blank=True, null=True, verbose_name="Transporter Doc Date")
    transport_reason = models.TextField(blank=True, null=True, default='Refilling only, No Commercial involvement.', verbose_name="Transport Reason")
    courier_partner = models.CharField(max_length=50, blank=True, null=True, default='OTHER', verbose_name="Courier / Carrier Partner")
    tracking_status = models.CharField(max_length=50, blank=True, null=True, default='Booked', verbose_name="Tracking Status")
    custom_tracking_url = models.CharField(max_length=500, blank=True, null=True, verbose_name="Manual / Custom Tracking URL")
    skip_reminder = models.BooleanField(default=False, verbose_name="Skip Payment Reminder")
    
    # Totals
    subtotal = models.DecimalField(max_digits=15, decimal_places=2, default=0.00)
    tax_total = models.DecimalField(max_digits=15, decimal_places=2, default=0.00)
    grand_total = models.DecimalField(max_digits=15, decimal_places=2, default=0.00)
    terms_and_conditions = models.TextField(blank=True, null=True)
    show_gst = models.BooleanField(default=False)
    split_gst = models.BooleanField(default=False)
    force_igst = models.BooleanField(default=False)
    show_payment_summary = models.BooleanField(default=True)
    payment_milestones = models.TextField(blank=True, null=True)
    numbering_mode = models.CharField(max_length=10, default='auto')
    table_columns = models.JSONField(blank=True, null=True)
    enable_warranty = models.BooleanField(default=False)
    shipping_address = models.TextField(blank=True, null=True)
    shipping_name = models.CharField(max_length=255, blank=True, null=True, verbose_name="Shipping Name")
    repeat_header = models.BooleanField(default=False)
    
    # Seller / Dispatch Location Details (Bill From & Ship From)
    bill_from_name = models.CharField(max_length=255, blank=True, null=True, verbose_name="Bill From Name")
    bill_from_address = models.TextField(blank=True, null=True, verbose_name="Bill From Address")
    bill_from_gstin = models.CharField(max_length=15, blank=True, null=True, verbose_name="Bill From GSTIN")
    ship_from_name = models.CharField(max_length=255, blank=True, null=True, verbose_name="Ship From Name / Dispatch Location")
    ship_from_address = models.TextField(blank=True, null=True, verbose_name="Ship From Address / Warehouse")
    ship_from_gstin = models.CharField(max_length=15, blank=True, null=True, verbose_name="Ship From GSTIN")

    # Custom Bill To (Buyer / Client Billing Address)
    billing_name = models.CharField(max_length=255, blank=True, null=True, verbose_name="Bill To Name")
    billing_address = models.TextField(blank=True, null=True, verbose_name="Bill To Address")
    billing_gstin = models.CharField(max_length=15, blank=True, null=True, verbose_name="Bill To GSTIN")
    
    DISCOUNT_TYPES = (
        ('none', 'No Discount'),
        ('fixed', 'Global Fixed'),
        ('percentage', 'Global Percentage'),
        ('individual', 'Individual (₹)'),
        ('individual_pct', 'Individual (%)'),
    )
    discount_type = models.CharField(max_length=15, choices=DISCOUNT_TYPES, default='none')
    discount_value = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))

    @property
    def ordered_items(self):
        return self.items.all().order_by('id')

    @property
    def gross_subtotal(self):
        return sum(item.quantity * item.unit_price for item in self.items.all())

    @property
    def total_discount(self):
        return sum(item.discount for item in self.items.all())

    @property
    def effective_discount_percent(self):
        if self.discount_type == 'percentage':
            val = float(self.discount_value or 0)
            return int(val) if val == int(val) else round(val, 2)
        if self.total_discount and self.total_discount > 0 and self.gross_subtotal and self.gross_subtotal > 0:
            pct = float((self.total_discount / self.gross_subtotal) * 100)
            val = round(pct, 2)
            return int(val) if val == int(val) else val
        return None

    @property
    def display_billing_name(self):
        return (self.billing_name or '').strip() or (self.contact.name if self.contact else '')

    @property
    def display_billing_address(self):
        return (self.billing_address or '').strip() or (self.contact.address if self.contact else '')

    @property
    def display_billing_gstin(self):
        return (self.billing_gstin or '').strip() or (self.contact.gstin if self.contact else '')

    @property
    def has_custom_bill_to(self):
        return bool((self.billing_name or '').strip() or (self.billing_address or '').strip() or (self.billing_gstin or '').strip())

    @property
    def show_pricing(self):
        if self.type != 'CHL':
            return True
        return bool(
            (self.gross_subtotal and self.gross_subtotal > 0)
            or (self.subtotal and self.subtotal > 0)
            or (self.tax_total and self.tax_total > 0)
            or (self.grand_total and self.grand_total > 0)
        )

    @property
    def show_gst_in_print(self):
        if self.type != 'CHL':
            return bool(self.show_gst)
        return bool(self.show_gst and self.tax_total and self.tax_total > 0)

    @property
    def is_eway_bill_satisfied(self):
        """
        Returns True if:
        - The document is NOT an Invoice ('INV') or Delivery Challan ('CHL'), OR
        - An E-Way bill file has been uploaded directly, OR
        - An E-Way bill number is already entered, OR
        - An E-Way bill is explicitly marked as not required, OR
        - An EDMS document is already linked to this document with 'E-Way Bill' in title/category.
        """
        if self.type not in ('INV', 'CHL'):
            return True
        if bool(self.eway_bill_file or self.eway_bill or self.eway_bill_not_required):
            return True
        if hasattr(self, 'linked_edms_list') and self.linked_edms_list:
            for ed in self.linked_edms_list:
                t = (getattr(ed, 'title', '') or '').lower()
                c = str(getattr(ed, 'category', '') or '').lower()
                if 'eway' in t or 'e-way' in t or 'eway' in c or 'e-way' in c:
                    return True
        return False

    def get_access_token(self):
        """Generate a cryptographically signed unguessable access token for public sharing without login."""
        from django.core.signing import Signer
        signer = Signer(salt="document-public-view-salt")
        return signer.sign(str(self.id))

    @classmethod
    def get_default_terms(cls, document_type):
        DEFAULT_TERMS_QTN = (
            "Payment: 40% advance with PO against PI, 30% After machine delivery and work start at site, 20% after machine Installation and commissioning & 10% after project handover.\n"
            "Delivery: Within 06 to 08 Weeks from date of PO & Payment confirmation\n"
            "Taxes: GST 18% As applicable on above price\n"
            "Freight or Courier : Free Door Delivery\n"
            "Quotation Validity: 15 days\n"
            "Warranty: 03 Year warranty on Products(Warranty excludes on wear parts like Torch and it's Hoses, Electrodes, Safety items and consumables)"
        )
        DEFAULT_TERMS_OTHER = (
            "Payment: 40% advance with PO against PI, 30% After machine delivery and work start at site, 20% after machine Installation and commissioning & 10% after project handover.\n"
            "Delivery: Within 06 to 08 Weeks from date of PO & Payment confirmation\n"
            "Taxes: GST 18% As applicable on above price\n"
            "Freight or Courier : Free Door Delivery\n"
            "Warranty: 03 Year warranty on Products(Warranty excludes on wear parts like Torch and it's Hoses, Electrodes, Safety items and consumables)"
        )
        if document_type == 'QTN':
            return DEFAULT_TERMS_QTN
        return DEFAULT_TERMS_OTHER

    @property
    def terms_list(self):
        # Respect company-wide "Show T&C" setting
        try:
            from config.models import CompanyProfile
            company = CompanyProfile.objects.first()
            if company and not company.show_terms:
                return []
        except Exception:
            pass

        terms = self.terms_and_conditions
        if terms is None:
            terms = self.get_default_terms(self.type)
        return [line.strip() for line in terms.split('\n') if line.strip()]

    @property
    def is_igst(self):
        if self.force_igst:
            return True
        from .services import TaxService
        return TaxService.is_igst(self.contact)

    @property
    def cgst_amount(self):
        return self.tax_total / 2

    @property
    def sgst_amount(self):
        return self.tax_total / 2

    @property
    def currency_symbol(self):
        return CURRENCY_SYMBOLS.get(self.currency, '₹')

    @property
    def effective_exchange_rate(self):
        """Returns the conversion rate from this document's currency to INR (e.g. 83.90 for USD)."""
        if not self.currency or self.currency == 'INR':
            return Decimal('1.0000')
        # If exchange_rate is explicitly set to a converted rate (> 1.0001 or != 1.0000)
        if self.exchange_rate and self.exchange_rate > 0 and self.exchange_rate != Decimal('1.0000'):
            return Decimal(str(self.exchange_rate))
        # If default 1.0000 exists on a foreign currency, dynamically fetch the live rate
        from documents.forex import get_live_exchange_rate
        return get_live_exchange_rate(self.currency, 'INR', for_date=self.date)

    @property
    def grand_total_inr(self):
        """Returns grand_total converted to INR based on effective_exchange_rate."""
        return (self.grand_total or Decimal('0.00')) * self.effective_exchange_rate

    @property
    def subtotal_inr(self):
        """Returns subtotal converted to INR based on effective_exchange_rate."""
        return (self.subtotal or Decimal('0.00')) * self.effective_exchange_rate

    @property
    def tax_total_inr(self):
        """Returns tax_total converted to INR based on effective_exchange_rate."""
        return (self.tax_total or Decimal('0.00')) * self.effective_exchange_rate

    @property
    def amount_paid_inr(self):
        """Returns amount_paid converted to INR based on effective_exchange_rate."""
        return Decimal(str(self.amount_paid or 0)) * self.effective_exchange_rate

    @property
    def balance_due_inr(self):
        """Returns balance_due converted to INR based on effective_exchange_rate."""
        return Decimal(str(self.balance_due or 0)) * self.effective_exchange_rate

    def to_words(self, amount):
        main_unit, sub_unit = CURRENCY_WORDS.get(self.currency, ('Rupees', 'Paise'))
        try:
            from num2words import num2words
            import math
            main_amt = math.floor(amount)
            sub_amt = round((amount - main_amt) * 100)
            
            lang = 'en_IN' if self.currency == 'INR' else 'en'
            main_words = num2words(main_amt, lang=lang).replace(',', '').title()
            if sub_amt > 0:
                sub_words = num2words(sub_amt, lang=lang).replace(',', '').title()
                return f"{main_words} {main_unit} and {sub_words} {sub_unit} Only"
            else:
                return f"{main_words} {main_unit} Only"
        except Exception:
            return f"{amount} {main_unit} Only"

    @property
    def amount_in_words(self):
        return self.to_words(self.grand_total)

    @property
    def subtotal_in_words(self):
        return self.to_words(self.subtotal)

    @property
    def payment_milestones_list(self):
        if not self.payment_milestones:
            return []
        import json
        try:
            return json.loads(self.payment_milestones)
        except Exception:
            return []

    def get_all_linked_document_numbers(self):
        """
        Recursively traverses all linked documents (via DocumentLink and source_document)
        to return all connected document numbers in the document lifecycle.
        """
        from django.contrib.contenttypes.models import ContentType
        from django.db.models import Q
        from core.models import DocumentLink

        visited_ids = {self.id}
        queue = [self.id]

        doc_ct = ContentType.objects.get_for_model(self.__class__)
        edms_ct = ContentType.objects.filter(app_label='edms', model='edmsdocument').first()

        while queue:
            curr_id = queue.pop(0)

            # 1. DocumentLink links
            link_q = (
                Q(source_type=doc_ct, source_id=str(curr_id)) |
                Q(target_type=doc_ct, target_id=str(curr_id))
            )
            if edms_ct:
                link_q |= (Q(source_type=edms_ct, source_id=str(curr_id)) |
                           Q(target_type=edms_ct, target_id=str(curr_id)))

            links = DocumentLink.objects.filter(link_q).exclude(link_type='excluded').values_list(
                'source_type_id', 'source_id', 'target_type_id', 'target_id'
            )

            for s_ct_id, s_id, t_ct_id, t_id in links:
                for ct_id, oid in [(s_ct_id, s_id), (t_ct_id, t_id)]:
                    try:
                        doc_int = int(oid)
                        if doc_int not in visited_ids:
                            if ct_id == doc_ct.id or Document.objects.filter(id=doc_int).exists():
                                visited_ids.add(doc_int)
                                queue.append(doc_int)
                    except (ValueError, TypeError):
                        pass

            # 2. source_document relationships
            related_docs = Document.objects.filter(
                Q(id=curr_id) | Q(source_document_id=curr_id)
            ).values_list('id', 'source_document_id')

            for d_id, src_id in related_docs:
                if d_id and d_id not in visited_ids:
                    visited_ids.add(d_id)
                    queue.append(d_id)
                if src_id and src_id not in visited_ids:
                    visited_ids.add(src_id)
                    queue.append(src_id)

        return list(Document.objects.filter(id__in=visited_ids).values_list('number', flat=True))

    @property
    def amount_paid(self):
        if hasattr(self, '_cached_amount_paid'):
            return self._cached_amount_paid
        from django.db.models import Sum
        from payments.models import Payment
        doc_numbers = self.get_all_linked_document_numbers()
        val = Payment.objects.filter(document_ref__in=doc_numbers).aggregate(t=Sum('amount'))['t']
        self._cached_amount_paid = Decimal(str(val)) if val is not None else Decimal('0.00')
        return self._cached_amount_paid

    @property
    def payments_list(self):
        from payments.models import Payment
        doc_numbers = self.get_all_linked_document_numbers()
        return Payment.objects.filter(document_ref__in=doc_numbers).order_by('-date')

    @property
    def unadjusted_amount(self):
        gt = self.grand_total if self.grand_total is not None else Decimal('0.00')
        adj = self.adjusted_amount if self.adjusted_amount is not None else Decimal('0.00')
        return max(Decimal('0.00'), gt - adj)

    @property
    def ref_invoice_display(self):
        if self.type not in ['CRN', 'DBN']:
            return ''
        if self.original_invoice_number:
            return self.original_invoice_number
        if self.source_document and self.source_document.type == 'INV':
            return self.source_document.number
        return ''

    @property
    def ref_invoice_date_display(self):
        if self.type not in ['CRN', 'DBN']:
            return None
        if self.original_invoice_date:
            return self.original_invoice_date
        if self.source_document and self.source_document.type == 'INV' and self.source_document.date:
            return self.source_document.date
        return None

    @property
    def credit_notes_adjusted(self):
        """Total credit note amount adjusted against this invoice."""
        val = self.note_adjustments_as_invoice.filter(note__type='CRN').aggregate(t=models.Sum('amount'))['t']
        return Decimal(str(val)) if val is not None else Decimal('0.00')

    @property
    def credit_note_adjustments_list(self):
        """Credit note (CRN) adjustments applied against this invoice, with note & origin invoice preloaded."""
        return (
            self.note_adjustments_as_invoice
            .filter(note__type='CRN')
            .select_related('note', 'note__source_document')
            .order_by('adjustment_date', 'id')
        )

    @property
    def debit_notes_adjusted(self):
        """Total debit note amount adjusted against this invoice."""
        val = self.note_adjustments_as_invoice.filter(note__type='DBN').aggregate(t=models.Sum('amount'))['t']
        return Decimal(str(val)) if val is not None else Decimal('0.00')

    @property
    def adjustments_as_invoice(self):
        """Convenience property for adjustments applied to this document as an invoice."""
        return self.note_adjustments_as_invoice

    @property
    def adjustments_as_note(self):
        """Convenience property for adjustments made using this document as a credit/debit note."""
        return self.note_adjustments_as_note

    @property
    def net_grand_total(self):
        """Net invoice amount after applying credit notes and debit notes."""
        gt = self.grand_total if self.grand_total is not None else Decimal('0.00')
        return max(Decimal('0.00'), gt - self.credit_notes_adjusted + self.debit_notes_adjusted)

    @property
    def balance_due(self):
        net_total = self.net_grand_total
        bal = Decimal(str(net_total)) - Decimal(str(self.amount_paid or 0))
        return max(Decimal('0.00'), bal)

    @property
    def payment_percentage(self):
        gt = self.grand_total if self.grand_total is not None else Decimal('0.00')
        if not gt or gt <= 0:
            return 0
        paid = Decimal(str(self.amount_paid or 0))
        pct = (paid / gt) * Decimal('100')
        return round(float(pct), 1)

    @property
    def has_payment_reminder(self):
        try:
            return self.payment_reminders.filter(is_completed=False).exists()
        except Exception:
            return False

    @property
    def lifecycle_payment_status(self):
        """
        Calculates payment status by checking if this document is an invoice
        and checking any child/linked documents that are invoices.
        """
        if self.type == 'INV':
            if self.balance_due <= 0 and self.grand_total > 0:
                return 'Paid'
            elif self.amount_paid > 0:
                return 'Partially Paid'
            return 'Unpaid'

        doc_numbers = self.get_all_linked_document_numbers()
        linked_invoices = list(Document.objects.filter(number__in=doc_numbers, type='INV'))

        if linked_invoices:
            total_invoiced = sum(inv.grand_total for inv in linked_invoices)
            # Batch-fetch all payments for these invoices in ONE query (avoids N+1)
            from django.db.models import Sum
            from payments.models import Payment
            inv_numbers = [inv.number for inv in linked_invoices]
            total_paid_agg = Payment.objects.filter(document_ref__in=inv_numbers).aggregate(t=Sum('amount'))['t']
            total_paid = Decimal(str(total_paid_agg)) if total_paid_agg else Decimal('0.00')
            if total_invoiced > 0:
                if total_paid >= total_invoiced:
                    return 'Paid'
                elif total_paid > 0:
                    return 'Partially Paid'
                return 'Unpaid'

        if self.amount_paid > 0:
            if self.balance_due <= 0 and self.grand_total > 0:
                return 'Paid'
            return 'Partially Paid'

        return 'N/A'


    @property
    def has_linked_invoice(self):
        """
        Returns True if this document is an Invoice or is linked to at least one Tax Invoice.
        """
        if self.type == 'INV':
            return True
        doc_numbers = self.get_all_linked_document_numbers()
        return Document.objects.filter(number__in=doc_numbers, type='INV').exclude(id=self.id).exists()

    def get_linked_documents(self):
        from django.contrib.contenttypes.models import ContentType
        from django.db.models import Q
        from core.models import DocumentLink
        
        doc_ct = ContentType.objects.get_for_model(self.__class__)
        edms_ct = ContentType.objects.filter(app_label='edms', model='edmsdocument').first()

        q = (
            Q(source_type=doc_ct, source_id=str(self.id)) | 
            Q(target_type=doc_ct, target_id=str(self.id))
        )
        if edms_ct:
            q |= Q(source_type=edms_ct, source_id=str(self.id))
            q |= Q(target_type=edms_ct, target_id=str(self.id))

        return DocumentLink.objects.filter(q).exclude(link_type='excluded').order_by('-created_at')

    @property
    def tracker_order(self):
        """
        Returns the Tracker Order if this document (or its PO reference number)
        is linked to or imported into the Tracking Dashboard.
        """
        try:
            from tracker.models import Order as TrackerOrder
            from core.models import DocumentLink
            from django.contrib.contenttypes.models import ContentType
            from django.db.models import Q
            
            # 1. Check direct DocumentLink
            doc_ct = ContentType.objects.get_for_model(self.__class__)
            order_ct = ContentType.objects.get_for_model(TrackerOrder)
            links = DocumentLink.objects.filter(
                (Q(source_type=order_ct) & Q(target_type=doc_ct, target_id=str(self.id))) |
                (Q(target_type=order_ct) & Q(source_type=doc_ct, source_id=str(self.id)))
            )
            for lk in links:
                ord_id = lk.source_id if lk.source_type == order_ct else lk.target_id
                matched_ord = TrackerOrder.objects.filter(id=ord_id).first()
                if matched_ord:
                    return matched_ord

            all_numbers = self.get_all_linked_document_numbers() if hasattr(self, 'get_all_linked_document_numbers') else [self.number]
            if self.number not in all_numbers:
                all_numbers.append(self.number)
            
            q_filter = Q(order_number__in=all_numbers)
            if self.po_reference_number:
                q_filter |= Q(order_number__iexact=self.po_reference_number)
            if self.project_name:
                q_filter |= Q(order_number__iexact=self.project_name)
            
            for num in all_numbers:
                if num:
                    q_filter |= Q(remark__icontains=num)
            
            return TrackerOrder.objects.filter(q_filter).first()
        except Exception:
            return None

    @property
    def is_in_tracker(self):
        return self.tracker_order is not None

    class Meta:
        ordering = ['-date', '-id']
        indexes = [
            models.Index(fields=['number']),
            models.Index(fields=['type', 'date']),
            models.Index(fields=['contact', 'date']),
            models.Index(fields=['status']),
        ]

    def __str__(self):
        return f"{self.type} - {self.number} ({self.status})"


class DocumentItem(models.Model):
    document = models.ForeignKey(Document, on_delete=models.CASCADE, related_name='items')
    product = models.ForeignKey(Product, on_delete=models.CASCADE)
    name = models.CharField(max_length=255, blank=True, null=True)
    description = models.TextField(blank=True, null=True)
    part_number = models.CharField(max_length=100, blank=True, null=True)
    serial_number = models.TextField(blank=True, null=True, verbose_name="Serial Number")
    has_warranty = models.BooleanField(default=False)
    model = models.CharField(max_length=100, blank=True, null=True)
    warranty_period = models.CharField(max_length=50, blank=True, null=True)
    warranty_start_date = models.DateField(blank=True, null=True)
    unit = models.CharField(max_length=20, blank=True, null=True)
    hsn_code = models.CharField(max_length=50, blank=True, null=True)
    quantity = models.DecimalField(max_digits=15, decimal_places=2)
    unit_price = models.DecimalField(max_digits=15, decimal_places=2)
    discount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    tax_rate = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('18.00'))
    tax_amount = models.DecimalField(max_digits=15, decimal_places=2, default=Decimal('0.00'))
    total = models.DecimalField(max_digits=15, decimal_places=2)

    def save(self, *args, **kwargs):
        base = (self.quantity * self.unit_price) - self.discount
        self.tax_amount = money(base * (self.tax_rate / 100))
        self.total = money(base + self.tax_amount)
        super().save(*args, **kwargs)

    @property
    def base_amount(self):
        return (self.quantity * self.unit_price) - self.discount

    @property
    def gross_amount(self):
        return (self.quantity or Decimal('0.00')) * (self.unit_price or Decimal('0.00'))

    @property
    def discount_percent(self):
        gross = self.gross_amount
        if gross and gross > 0 and self.discount and self.discount > 0:
            pct = (self.discount / gross) * 100
            val = round(float(pct), 2)
            return int(val) if val == int(val) else val
        return None

    class Meta:
        ordering = ['id']

    def __str__(self):
        return f"{self.product.name} - {self.document.number}"


class InstallationCertificate(models.Model):
    """
    Stores the additional header information required for an Installation Certificate.
    The warranty product rows are derived from DocumentItem records on the linked document.
    """
    MACHINE_STATUS_CHOICES = (
        ('OK', 'Working / OK'),
        ('FAULT', 'Faulty'),
        ('PARTIAL', 'Partially Working'),
        ('PENDING', 'Pending Commissioning'),
    )

    document = models.OneToOneField(
        Document,
        on_delete=models.CASCADE,
        related_name='installation_certificate',
        verbose_name='Source Document',
    )

    # General Information
    date_of_installation = models.DateField(verbose_name='Date of Installation')
    installed_by = models.CharField(max_length=255, verbose_name='Installed By (Technician)')
    inspected_by = models.CharField(max_length=255, blank=True, null=True, verbose_name='Inspected / Supervised By')
    place_of_installation = models.CharField(max_length=255, blank=True, null=True, verbose_name='Place of Installation')
    project_name = models.CharField(max_length=255, blank=True, null=True, verbose_name='Project Name')
    site_address = models.TextField(blank=True, null=True, verbose_name='Site Address')
    working_details = models.TextField(blank=True, null=True, verbose_name='Working Details / Commissioning Scope')
    remarks = models.TextField(blank=True, null=True, verbose_name='Remarks / Notes')

    # Custom Certificate Number & Header Contact Info
    custom_certificate_number = models.CharField(max_length=100, blank=True, null=True, verbose_name='Certificate Number')
    company_contact = models.CharField(max_length=100, blank=True, null=True, verbose_name='Company Contact Number')
    company_email = models.CharField(max_length=150, blank=True, null=True, verbose_name='Company Email ID')
    company_address = models.TextField(blank=True, null=True, verbose_name='Company Header Address')

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    DEFAULT_COMPANY_CONTACT = "+91 9762346016"
    DEFAULT_COMPANY_EMAIL = "sales@odtechsolutions.com"
    DEFAULT_COMPANY_ADDRESS = "Plot No. 478, Jaripada, Urali, Bhubaneswar - 754020"

    DEFAULT_WORKING_DETAILS = (
        "1. All equipment has been unboxed and inspected for physical damage; everything has been found to be in good condition.\n"
        "2. Machine mounting and physical positioning completed as per site layout.\n"
        "3. Power supply, earthing, and electrical connections verified and connected within specified voltage limits.\n"
        "4. Gas/air/chiller pipelines and accessory connections completed and leak-tested.\n"
        "5. Control unit switched ON; all I/O signals, teach pendant, and parameter settings configured.\n"
        "6. Dry run performed and motion/positions verified.\n"
        "7. Operational trials and test runs conducted in manual and automatic modes; output quality verified and found OK.\n"
        "8. Safety interlocks, limit switches, and emergency stops tested and functioning properly.\n"
        "9. Operators/maintenance team provided with basic operational briefing and handover.\n"
        "10. Equipment successfully commissioned and approved in prime working condition."
    )

    @property
    def certificate_number(self):
        if self.custom_certificate_number and self.custom_certificate_number.strip():
            return self.custom_certificate_number.strip()
        num = self.document.number if self.document else ''
        if not num:
            return 'N/A'
        import re
        cleaned = re.sub(r'^(OD-)?(INV|CHL|QTN|PRO|PO|CRN|DBN)-', '', num, flags=re.IGNORECASE)
        if cleaned.upper().startswith('OD-'):
            cleaned = cleaned[3:]
        return f"OD-ICWC-{cleaned}"

    @property
    def effective_company_contact(self):
        return self.company_contact.strip() if self.company_contact and self.company_contact.strip() else self.DEFAULT_COMPANY_CONTACT

    @property
    def effective_company_email(self):
        return self.company_email.strip() if self.company_email and self.company_email.strip() else self.DEFAULT_COMPANY_EMAIL

    @property
    def effective_company_address(self):
        return self.company_address.strip() if self.company_address and self.company_address.strip() else self.DEFAULT_COMPANY_ADDRESS

    @property
    def effective_working_details(self):
        return self.working_details if self.working_details else self.DEFAULT_WORKING_DETAILS

    @property
    def working_details_lines(self):
        text = self.effective_working_details
        return [line.strip() for line in text.splitlines() if line.strip()]

    class Meta:
        verbose_name = 'Installation Certificate'
        verbose_name_plural = 'Installation Certificates'

    def __str__(self):
        return f"Cert – {self.document.number} ({self.date_of_installation})"


class TrainingCertificate(models.Model):
    """
    Stores the additional header information required for a Training Certificate.
    The equipment & warranty rows are derived from DocumentItem records on the linked document.
    """
    TRAINING_STATUS_CHOICES = (
        ('COMPLETED', 'Completed'),
        ('PENDING', 'Pending Training'),
        ('PARTIAL', 'Partially Given'),
    )

    document = models.OneToOneField(
        Document,
        on_delete=models.CASCADE,
        related_name='training_certificate',
        verbose_name='Source Document',
    )

    # General Information
    date_of_training = models.DateField(verbose_name='Date of Training')
    trained_by = models.CharField(max_length=255, verbose_name='Trained By (Trainer)')
    inspected_by = models.CharField(max_length=255, blank=True, null=True, verbose_name='Supervised / Verified By')
    place_of_training = models.CharField(max_length=255, blank=True, null=True, verbose_name='Place of Training')
    project_name = models.CharField(max_length=255, blank=True, null=True, verbose_name='Project Name')
    site_address = models.TextField(blank=True, null=True, verbose_name='Site Address')
    training_details = models.TextField(blank=True, null=True, verbose_name='Training Details / Scope')
    remarks = models.TextField(blank=True, null=True, verbose_name='Remarks / Notes')

    # Custom Certificate Number & Header Contact Info
    custom_certificate_number = models.CharField(max_length=100, blank=True, null=True, verbose_name='Certificate Number')
    company_contact = models.CharField(max_length=100, blank=True, null=True, verbose_name='Company Contact Number')
    company_email = models.CharField(max_length=150, blank=True, null=True, verbose_name='Company Email ID')
    company_address = models.TextField(blank=True, null=True, verbose_name='Company Header Address')

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    DEFAULT_COMPANY_CONTACT = "+91 9762346016"
    DEFAULT_COMPANY_EMAIL = "sales@odtechsolutions.com"
    DEFAULT_COMPANY_ADDRESS = "Plot No. 478, Jaripada, Urali, Bhubaneswar - 754020"

    DEFAULT_TRAINING_DETAILS = (
        "1. Equipment overview, components, controls, and standard operating procedures explained to designated personnel.\n"
        "2. Workplace safety precautions, PPE requirements, interlocks, and emergency stop procedures demonstrated.\n"
        "3. Hands-on operational training conducted for setup, parameter configuration, and normal running cycles.\n"
        "4. Routine care, basic troubleshooting, and preventive maintenance guidelines briefed and acknowledged."
    )

    @property
    def certificate_number(self):
        if self.custom_certificate_number and self.custom_certificate_number.strip():
            return self.custom_certificate_number.strip()
        num = self.document.number if self.document else ''
        if not num:
            return 'N/A'
        import re
        cleaned = re.sub(r'^(OD-)?(INV|CHL|QTN|PRO|PO|CRN|DBN)-', '', num, flags=re.IGNORECASE)
        if cleaned.upper().startswith('OD-'):
            cleaned = cleaned[3:]
        return f"OD-TC-{cleaned}-001"

    @property
    def effective_company_contact(self):
        return self.company_contact.strip() if self.company_contact and self.company_contact.strip() else self.DEFAULT_COMPANY_CONTACT

    @property
    def effective_company_email(self):
        return self.company_email.strip() if self.company_email and self.company_email.strip() else self.DEFAULT_COMPANY_EMAIL

    @property
    def effective_company_address(self):
        return self.company_address.strip() if self.company_address and self.company_address.strip() else self.DEFAULT_COMPANY_ADDRESS

    @property
    def effective_training_details(self):
        return self.training_details if self.training_details else self.DEFAULT_TRAINING_DETAILS

    @property
    def training_details_lines(self):
        text = self.effective_training_details
        return [line.strip() for line in text.splitlines() if line.strip()]

    class Meta:
        verbose_name = 'Training Certificate'
        verbose_name_plural = 'Training Certificates'

    def __str__(self):
        return f"Training Cert – {self.document.number} ({self.date_of_training})"


class NoteAdjustment(TimeStampedModel):
    """
    Tracks the adjustment/allocation of a Credit Note (CRN) or Debit Note (DBN)
    against a Tax Invoice (INV).
    """
    note = models.ForeignKey(Document, on_delete=models.CASCADE, related_name='note_adjustments_as_note')
    invoice = models.ForeignKey(Document, on_delete=models.CASCADE, related_name='note_adjustments_as_invoice')
    amount = models.DecimalField(max_digits=15, decimal_places=2)
    adjustment_date = models.DateField(default=timezone.now)
    notes = models.CharField(max_length=255, blank=True, null=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='created_note_adjustments'
    )

    class Meta:
        ordering = ['-adjustment_date', '-id']
        indexes = [
            models.Index(fields=['note', 'invoice']),
            models.Index(fields=['adjustment_date']),
        ]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        self.update_note_status()

    def delete(self, *args, **kwargs):
        note = self.note
        super().delete(*args, **kwargs)
        if note:
            total_adj = NoteAdjustment.objects.filter(note=note).aggregate(t=models.Sum('amount'))['t'] or Decimal('0.00')
            note.adjusted_amount = total_adj
            note.is_adjusted = (total_adj >= (note.grand_total or Decimal('0.00')) > 0)
            note.save(update_fields=['adjusted_amount', 'is_adjusted'])

    def update_note_status(self):
        if self.note:
            total_adj = NoteAdjustment.objects.filter(note=self.note).aggregate(t=models.Sum('amount'))['t'] or Decimal('0.00')
            self.note.adjusted_amount = total_adj
            self.note.is_adjusted = (total_adj >= (self.note.grand_total or Decimal('0.00')) > 0)
            self.note.save(update_fields=['adjusted_amount', 'is_adjusted'])

    def __str__(self):
        return f"{self.note.number} adjusted ₹{self.amount} against {self.invoice.number}"

