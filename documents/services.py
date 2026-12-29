from decimal import Decimal
import re

from django.conf import settings
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone

from core.utils import financial_year, money, to_decimal
from inventory.services import StockService

from .models import Document, DocumentItem


class NumberingService:
    DEFAULT_PREFIXES = {
        "QTN": "QTN-",
        "INV": "INV-",
        "PRO": "PRO-",
        "CHL": "CHL-",
        "PO": "PO-",
        "CRN": "CRN-",
        "DBN": "DBN-",
    }

    CONFIG_FIELDS = {
        "QTN": "quotation_prefix",
        "INV": "invoice_prefix",
        "CHL": "challan_prefix",
        "PO": "po_prefix",
    }

    @classmethod
    def prefix_for(cls, document_type):
        default = cls.DEFAULT_PREFIXES.get(document_type, f"{document_type}-")
        config_field = cls.CONFIG_FIELDS.get(document_type)
        if not config_field:
            return default

        try:
            from config.models import CompanyProfile

            company = CompanyProfile.objects.first()
            return getattr(company, config_field, default) if company else default
        except Exception:
            return default

    @classmethod
    def _parse_date(cls, value):
        import datetime
        if not value:
            return timezone.localdate()
        if isinstance(value, str):
            try:
                return datetime.date.fromisoformat(value.strip()[:10])
            except ValueError:
                return timezone.localdate()
        if isinstance(value, datetime.datetime):
            return value.date()
        return value

    @classmethod
    def _extract_sequence_number(cls, doc_number):
        if not doc_number:
            return None
        m = re.search(r'-(\d+)$', str(doc_number).strip())
        return int(m.group(1)) if m else None

    @classmethod
    def _active_format_regex(cls, fmt, type_code, fy_2=None, fy_4=None):
        """
        Build a strict regex matching ONLY documents using the active format prefix
        (e.g. OD-PO-26-12-844 for OD-{TYPE}-{FY}-{MM}-{N}).
        Prevents legacy/imported/external numbers (like OD-26-07-8264, OD-26-07-1201,
        VYP-TXN-1137, 1122132) from inflating the auto-increment sequence.
        """
        fy_part = (
            rf'(?:{re.escape(fy_2)}|{re.escape(fy_4)})'
            if (fy_2 and fy_4)
            else r'(?:\d{2}|\d{4})'
        )
        if '{TYPE}' in (fmt or ''):
            return re.compile(rf'^OD-{re.escape(type_code)}-{fy_part}-\d{{2}}-(\d+)$', re.IGNORECASE)
        return re.compile(rf'^OD-{fy_part}-\d{{2}}-(\d+)$', re.IGNORECASE)

    @classmethod
    def _get_type_code(cls, document_type):
        return {
            'QTN': 'QTN',
            'PRO': 'PI',
            'INV': 'INV',
            'PO':  'PO',
            'CHL': 'DC',
            'CRN': 'CN',
            'DBN': 'DN',
        }.get(document_type, document_type)

    @classmethod
    def _get_effective_format(cls, company, type_code):
        fmt = 'OD-{TYPE}-{FY}-{MM}-{N}'
        if company and company.doc_number_format:
            fmt = company.doc_number_format
            if '{TYPE}' not in fmt:
                if 'OD-' in fmt:
                    fmt = fmt.replace('OD-', 'OD-{TYPE}-')
                else:
                    fmt = f'{type_code}-{fmt}'
        return fmt

    @classmethod
    def _max_used_sequence(cls, document_type, type_code, fy_2, fy_4, fmt, exclude_doc_id=None):
        """
        Find the highest numeric sequence {N} already used for this document type
        matching the ACTIVE format within the same financial year — regardless of
        month {MM} or numbering_mode.
        """
        qs = Document.objects.filter(type=document_type)
        if exclude_doc_id:
            qs = qs.exclude(id=exclude_doc_id)

        fy_re = cls._active_format_regex(fmt, type_code, fy_2, fy_4)
        max_seq = 0
        for num in qs.values_list('number', flat=True):
            if not num:
                continue
            m = fy_re.match(num.strip())
            if m:
                val = int(m.group(1))
                if val > max_seq:
                    max_seq = val
        return max_seq

    @classmethod
    def generate_document_number(cls, document_type, document_date=None, exclude_doc_id=None):
        document_date = cls._parse_date(document_date)

        # Compute FY parts
        year = document_date.year
        if document_date.month < 4:
            start_year = year - 1
            end_year = year
        else:
            start_year = year
            end_year = year + 1
        fy_2  = str(start_year)[-2:]          # e.g. "26"
        fy_4  = f"{str(start_year)[-2:]}{str(end_year)[-2:]}"  # e.g. "2627"

        month_str = document_date.strftime("%m")
        type_code = cls._get_type_code(document_type)

        # Read configured format and last sequence from CompanyProfile
        fmt = 'OD-{TYPE}-{FY}-{MM}-{N}'  # default
        configured_seq = 0

        config_field_map = {
            'QTN': 'seq_qtn',
            'INV': 'seq_inv',
            'PRO': 'seq_pro',
            'CHL': 'seq_chl',
            'PO':  'seq_po',
            'CRN': 'seq_crn',
            'DBN': 'seq_dbn',
        }

        try:
            from config.models import CompanyProfile
            company = CompanyProfile.objects.first()
            if company:
                fmt = cls._get_effective_format(company, type_code)
                config_field = config_field_map.get(document_type)
                if config_field:
                    configured_seq = getattr(company, config_field, 0) or 0
        except Exception:
            pass

        # Use the higher of configured sequence and actual highest active-format sequence in this FY
        # so month rollovers never reuse sequence numbers from earlier months.
        try:
            max_used_seq = cls._max_used_sequence(
                document_type, type_code, fy_2, fy_4, fmt, exclude_doc_id=exclude_doc_id
            )
        except Exception:
            max_used_seq = 0

        next_number = max(configured_seq, max_used_seq) + 1

        # Guarantee strict uniqueness (n+1 loop)
        while True:
            candidate = (
                fmt
                .replace('{TYPE}', type_code)
                .replace('{FYFY}', fy_4)
                .replace('{FY}',   fy_2)
                .replace('{MM}',   month_str)
                .replace('{N}',    str(next_number))
            )
            qs = Document.objects.filter(number=candidate)
            if exclude_doc_id:
                qs = qs.exclude(id=exclude_doc_id)
            if not qs.exists():
                return candidate
            next_number += 1

    @classmethod
    def bump_sequence(cls, document_type, used_number=None):
        config_field_map = {
            'QTN': 'seq_qtn',
            'INV': 'seq_inv',
            'PRO': 'seq_pro',
            'CHL': 'seq_chl',
            'PO':  'seq_po',
            'CRN': 'seq_crn',
            'DBN': 'seq_dbn',
        }
        config_field = config_field_map.get(document_type)
        if not config_field:
            return

        try:
            from config.models import CompanyProfile
            with transaction.atomic():
                company = CompanyProfile.objects.select_for_update().first()
                if company:
                    current_val = getattr(company, config_field, 0) or 0
                    if used_number is not None:
                        type_code = cls._get_type_code(document_type)
                        fmt = cls._get_effective_format(company, type_code)
                        active_re = cls._active_format_regex(fmt, type_code)
                        m = active_re.match(str(used_number).strip())
                        if not m:
                            # Ignore legacy/external/custom manual numbers so they never inflate seq_*
                            return
                        new_val = max(current_val, int(m.group(1)))
                    else:
                        new_val = current_val + 1
                    if new_val != current_val:
                        setattr(company, config_field, new_val)
                        company.save(update_fields=[config_field])
        except Exception:
            pass


class TaxService:
    COMPANY_STATE_TOKENS = {"odisha", "orissa", "21", "21-odisha"}

    @classmethod
    def is_igst(cls, contact):
        if contact and contact.gstin and len(contact.gstin) >= 2:
            state_code = contact.gstin[:2]
            return state_code not in ["21"]
        return False

    @staticmethod
    def calculate_line(quantity, rate, tax_rate, discount=0):
        quantity = to_decimal(quantity)
        rate = to_decimal(rate)
        tax_rate = to_decimal(tax_rate)
        discount = to_decimal(discount)

        taxable_amount = money((quantity * rate) - discount)
        tax_amount = money(taxable_amount * tax_rate / Decimal("100"))
        total = money(taxable_amount + tax_amount)
        return {
            "taxable_amount": taxable_amount,
            "tax_amount": tax_amount,
            "total": total,
        }

    @classmethod
    def calculate_document_totals(cls, items, show_gst=True):
        subtotal = Decimal("0.00")
        tax_total = Decimal("0.00")
        grand_total = Decimal("0.00")

        for item in items:
            line = cls.calculate_line(
                item.get("qty", 0),
                item.get("rate", 0),
                item.get("tax", 0) if show_gst else 0,
                item.get("discount", 0),
            )
            subtotal += line["taxable_amount"]
            tax_total += line["tax_amount"]
            grand_total += line["total"]

        return {
            "subtotal": money(subtotal),
            "tax_total": money(tax_total),
            "grand_total": money(grand_total),
        }


class PDFService:
    TEMPLATE_MAP = {
        "QTN": "documents/quotation.html",
        "CHL": "documents/challan.html",
        "PO": "documents/purchase_order.html",
        "INV": "documents/invoice.html",
        "PRO": "documents/invoice.html",
        "CRN": "documents/invoice.html",
        "DBN": "documents/invoice.html",
    }

    @classmethod
    def template_for(cls, document_type):
        return cls.TEMPLATE_MAP.get(document_type, "documents/quotation.html")

    @staticmethod
    def asset_context(for_pdf=False):
        if for_pdf:
            static_base = settings.BASE_DIR / "static"
            return {
                "logo_url": (static_base / "img/logo.png").as_uri(),
                "stamp_url": (static_base / "img/stamp.png").as_uri(),
                "sign_url": (static_base / "img/sign.png").as_uri(),
                "phone_icon": (static_base / "img/phone.png").as_uri(),
                "email_icon": (static_base / "img/email.png").as_uri(),
                "location_icon": (static_base / "img/location.png").as_uri(),
            }
        else:
            return {
                "logo_url": "/static/img/logo.png",
                "stamp_url": "/static/img/stamp.png",
                "sign_url": "/static/img/sign.png",
                "phone_icon": "/static/img/phone.png",
                "email_icon": "/static/img/email.png",
                "location_icon": "/static/img/location.png",
            }

    @classmethod
    def render_html(cls, document, request=None, for_pdf=False):
        from config.models import CompanyProfile
        company = CompanyProfile.objects.first()
        context = {
            "doc": document,
            "is_pdf": for_pdf,
            "header_address": getattr(company, 'header_address', '') or '',
            **cls.asset_context(for_pdf=for_pdf)
        }
        return render_to_string(cls.template_for(document.type), context, request=request)

    @classmethod
    def render_pdf(cls, document, request=None):
        import weasyprint

        html_string = cls.render_html(document, request=request, for_pdf=True)
        html_doc = weasyprint.HTML(
            string=html_string,
            base_url=settings.BASE_DIR.as_uri() + "/",
        )

        # ── Step 1: Render at 50000pt tall to measure EXACT content height ──
        # We use a massive height so it definitely fits on 1 page without artificial breaks.
        measure_css = weasyprint.CSS(string="@page { size: 595pt 50000pt; margin: 0; }")
        doc_wp = html_doc.render(stylesheets=[measure_css])
        
        # Get the height of the root <html> element (which contains body and all content)
        page = doc_wp.pages[0]
        html_box = page._page_box.children[0]
        total_height_pt = html_box.height * 0.75
        total_width_pt  = page.width * 0.75

        # ── Step 2: Re-render with a custom @page height = content height ──
        # Add a small buffer so the footer's bottom edge isn't clipped.
        BOTTOM_BUFFER_PT = 5
        override_css = weasyprint.CSS(string=f"""
            @page {{
                size: {total_width_pt}pt {total_height_pt + BOTTOM_BUFFER_PT}pt;
                margin: 0;
            }}
        """)

        html_string2 = cls.render_html(document, request=request, for_pdf=True)
        return weasyprint.HTML(
            string=html_string2,
            base_url=settings.BASE_DIR.as_uri() + "/",
        ).write_pdf(
            stylesheets=[override_css],
        )


class DocumentService:
    @staticmethod
    def apportion_discount(discount_type, discount_value, items):
        discount_value = to_decimal(discount_value)

        # Calculate gross bases
        gross_bases = []
        total_gross = Decimal('0.00')
        for item in items:
            qty = to_decimal(item.get('qty', 0))
            rate = to_decimal(item.get('rate', 0))
            gross = qty * rate
            gross_bases.append(gross)
            total_gross += gross

        if discount_type == 'fixed':
            if total_gross > 0:
                allocated_total = Decimal('0.00')
                for i, item in enumerate(items):
                    gross = gross_bases[i]
                    item_discount = money(discount_value * gross / total_gross)
                    item['discount'] = item_discount
                    allocated_total += item_discount

                diff = discount_value - allocated_total
                if diff != 0 and len(items) > 0:
                    max_idx = gross_bases.index(max(gross_bases))
                    items[max_idx]['discount'] += diff
            else:
                for item in items:
                    item['discount'] = Decimal('0.00')

        elif discount_type == 'percentage':
            for i, item in enumerate(items):
                gross = gross_bases[i]
                item['discount'] = money(gross * discount_value / Decimal('100.00'))

        elif discount_type in ['individual', 'individual_pct']:
            for item in items:
                item['discount'] = to_decimal(item.get('discount', 0))

        else:
            for item in items:
                item['discount'] = Decimal('0.00')

    @staticmethod
    @transaction.atomic
    def create_document(document_type, contact_id, items, **kwargs):
        terms = kwargs.get("terms_and_conditions")
        if terms is None:
            terms = Document.get_default_terms(document_type)
        # Allow caller to specify an explicit invoice date; fall back to today
        invoice_date = kwargs.get("invoice_date") or None
        doc_date_kwargs = {"date": invoice_date} if invoice_date else {}

        source_order = kwargs.get("source_order")
        po_ref_num = kwargs.get("po_reference_number") or (source_order.order_number if source_order else None) or None

        doc_number = kwargs.get("number") or NumberingService.generate_document_number(
            document_type,
            document_date=invoice_date,
        )
        document = Document.objects.create(
            type=document_type,
            status=kwargs.get("status", "Draft"),
            number=doc_number,
            numbering_mode=kwargs.get("numbering_mode", "auto"),
            **doc_date_kwargs,
            contact_id=contact_id,
            project_name=kwargs.get("project_name") or None,
            site_address=kwargs.get("site_address") or None,
            eway_bill=kwargs.get("eway_bill") or None,
            eway_bill_date=kwargs.get("eway_bill_date") or None,
            po_reference_number=po_ref_num,
            po_date=kwargs.get("po_date") or None,
            place_of_supply=kwargs.get("place_of_supply", "21-Odisha"),
            quotation_asked_by=kwargs.get("quotation_asked_by") or None,
            transporter_details=kwargs.get("transporter_details", "Local Transportation"),
            vehicle_number=kwargs.get("vehicle_number") or None,
            transport_doc_no=kwargs.get("transport_doc_no") or None,
            transport_doc_date=kwargs.get("transport_doc_date") or None,
            transport_reason=kwargs.get("transport_reason", "Refilling only, No Commercial involvement."),
            terms_and_conditions=terms,
            currency=kwargs.get("currency", "INR"),
            exchange_rate=(
                Decimal("1.0000") if kwargs.get("currency", "INR") == "INR"
                else (
                    Decimal(str(kwargs.get("exchange_rate"))) if (kwargs.get("exchange_rate") and float(kwargs.get("exchange_rate") or 0) > 0)
                    else __import__("documents.forex", fromlist=["get_live_exchange_rate"]).get_live_exchange_rate(kwargs.get("currency", "USD"), "INR", for_date=kwargs.get("invoice_date") or None)
                )
            ),
            show_gst=kwargs.get("show_gst", False),
            split_gst=kwargs.get("split_gst", False),
            force_igst=kwargs.get("force_igst", False),
            show_payment_summary=kwargs.get("show_payment_summary", True),
            discount_type=kwargs.get("discount_type", "none"),
            discount_value=kwargs.get("discount_value", Decimal("0.00")),
            payment_milestones=kwargs.get("payment_milestones") or None,
            table_columns=kwargs.get("table_columns") or None,
            enable_warranty=kwargs.get("enable_warranty", False),
            shipping_address=kwargs.get("shipping_address") or None,
            shipping_name=kwargs.get("shipping_name") or None,
            bill_from_name=kwargs.get("bill_from_name") or None,
            bill_from_address=kwargs.get("bill_from_address") or None,
            bill_from_gstin=kwargs.get("bill_from_gstin") or None,
            ship_from_name=kwargs.get("ship_from_name") or None,
            ship_from_address=kwargs.get("ship_from_address") or None,
            ship_from_gstin=kwargs.get("ship_from_gstin") or None,
            billing_name=kwargs.get("billing_name") or None,
            billing_address=kwargs.get("billing_address") or None,
            billing_gstin=kwargs.get("billing_gstin") or None,
            repeat_header=kwargs.get("repeat_header", False),
            source_document=kwargs.get("source_document"),
            original_invoice_number=(
                kwargs.get("original_invoice_number")
                or (kwargs.get("source_document").number if kwargs.get("source_document") and kwargs.get("source_document").type == 'INV' else None)
            ) if document_type in ['CRN', 'DBN'] else None,
            original_invoice_date=(
                kwargs.get("original_invoice_date")
                or (kwargs.get("source_document").date if kwargs.get("source_document") and kwargs.get("source_document").type == 'INV' else None)
            ) if document_type in ['CRN', 'DBN'] else None,
            note_reason=kwargs.get("note_reason") if document_type in ['CRN', 'DBN'] else None,
            created_by=kwargs.get("created_by"),
        )
        DocumentService.replace_items(document, items)

        source_doc = kwargs.get("source_document")
        if source_doc:
            from core.models import DocumentLink
            from django.contrib.contenttypes.models import ContentType
            doc_ct = ContentType.objects.get_for_model(Document)
            link_kind = 'credit_note' if document_type == 'CRN' else ('debit_note' if document_type == 'DBN' else 'converted')
            DocumentLink.objects.get_or_create(
                source_type=doc_ct,
                source_id=source_doc.id,
                target_type=doc_ct,
                target_id=document.id,
                defaults={'link_type': link_kind}
            )

        applied_notes = kwargs.get("applied_credit_notes") or []
        if applied_notes and document.type == 'INV':
            from documents.models import NoteAdjustment
            for item in applied_notes:
                try:
                    note_id = item.get('note_id')
                    adj_amount = Decimal(str(item.get('amount', 0)))
                    if note_id and adj_amount > 0:
                        crn_note = Document.objects.filter(id=note_id, type__in=['CRN', 'DBN']).first()
                        if crn_note and crn_note.unadjusted_amount > 0:
                            actual_adj = min(adj_amount, crn_note.unadjusted_amount)
                            NoteAdjustment.objects.create(
                                note=crn_note,
                                invoice=document,
                                amount=actual_adj,
                                created_by=kwargs.get("created_by"),
                                notes=f"Adjusted during invoice {document.number} creation"
                            )
                except Exception:
                    pass

        if source_order:
            from core.models import DocumentLink
            from django.contrib.contenttypes.models import ContentType
            order_ct = ContentType.objects.get_for_model(source_order.__class__)
            doc_ct = ContentType.objects.get_for_model(Document)
            DocumentLink.objects.get_or_create(
                source_type=order_ct,
                source_id=str(source_order.id),
                target_type=doc_ct,
                target_id=str(document.id),
                defaults={'link_type': 'order_document'}
            )

        NumberingService.bump_sequence(document_type, used_number=document.number)
        return document

    @staticmethod
    @transaction.atomic
    def update_document(document, document_type, contact_id, items, **kwargs):
        if "numbering_mode" in kwargs:
            document.numbering_mode = kwargs.get("numbering_mode")
        
        if document.type != document_type:
            document.type = document_type
            if document.numbering_mode == 'auto':
                document.number = NumberingService.generate_document_number(
                    document_type,
                    kwargs.get("invoice_date") or document.date,
                    exclude_doc_id=document.id
                )
                NumberingService.bump_sequence(document_type, used_number=document.number)
        
        if document.numbering_mode == 'manual' and kwargs.get("number"):
            document.number = kwargs.get("number")
            NumberingService.bump_sequence(document_type, used_number=document.number)

        document.contact_id = contact_id
        document.project_name = kwargs.get("project_name") or None
        document.site_address = kwargs.get("site_address") or None
        document.eway_bill = kwargs.get("eway_bill") or None
        if "eway_bill_date" in kwargs:
            document.eway_bill_date = kwargs.get("eway_bill_date") or None
        if "transporter_details" in kwargs:
            document.transporter_details = kwargs.get("transporter_details") or "Local Transportation"
        if "vehicle_number" in kwargs:
            document.vehicle_number = kwargs.get("vehicle_number") or None
        if "transport_doc_no" in kwargs:
            document.transport_doc_no = kwargs.get("transport_doc_no") or None
        if "transport_doc_date" in kwargs:
            document.transport_doc_date = kwargs.get("transport_doc_date") or None
        if "transport_reason" in kwargs:
            document.transport_reason = kwargs.get("transport_reason") or "Refilling only, No Commercial involvement."
        document.po_reference_number = kwargs.get("po_reference_number") or None
        document.po_date = kwargs.get("po_date") or None
        if document_type in ['CRN', 'DBN']:
            if "original_invoice_number" in kwargs:
                document.original_invoice_number = kwargs.get("original_invoice_number") or None
            if "original_invoice_date" in kwargs:
                document.original_invoice_date = kwargs.get("original_invoice_date") or None
            if "note_reason" in kwargs:
                document.note_reason = kwargs.get("note_reason") or None
        else:
            document.original_invoice_number = None
            document.original_invoice_date = None
            document.note_reason = None
        if "source_document" in kwargs:
            document.source_document = kwargs.get("source_document")
        if "invoice_date" in kwargs and kwargs["invoice_date"]:
            document.date = kwargs["invoice_date"]
        if "place_of_supply" in kwargs:
            document.place_of_supply = kwargs.get("place_of_supply")
        if "quotation_asked_by" in kwargs:
            document.quotation_asked_by = kwargs.get("quotation_asked_by") or None
        if "currency" in kwargs:
            document.currency = kwargs.get("currency") or "INR"
        if "exchange_rate" in kwargs or "currency" in kwargs:
            ex_rate_input = kwargs.get("exchange_rate")
            if document.currency == "INR":
                document.exchange_rate = Decimal("1.0000")
            elif ex_rate_input and float(ex_rate_input or 0) > 0:
                document.exchange_rate = Decimal(str(ex_rate_input))
            elif not document.exchange_rate or document.exchange_rate <= Decimal("1.0000"):
                from .forex import get_live_exchange_rate
                document.exchange_rate = get_live_exchange_rate(document.currency, "INR", for_date=document.date)
        if "terms_and_conditions" in kwargs:
            document.terms_and_conditions = kwargs.get("terms_and_conditions")
        if "show_gst" in kwargs:
            document.show_gst = kwargs.get("show_gst")
        if "split_gst" in kwargs:
            document.split_gst = kwargs.get("split_gst")
        if "force_igst" in kwargs:
            document.force_igst = kwargs.get("force_igst")
        if "show_payment_summary" in kwargs:
            document.show_payment_summary = kwargs.get("show_payment_summary")
        if "discount_type" in kwargs:
            document.discount_type = kwargs.get("discount_type")
        if "discount_value" in kwargs:
            document.discount_value = kwargs.get("discount_value")
        if "payment_milestones" in kwargs:
            document.payment_milestones = kwargs.get("payment_milestones")
        if "table_columns" in kwargs:
            document.table_columns = kwargs.get("table_columns")
        if "enable_warranty" in kwargs:
            document.enable_warranty = kwargs.get("enable_warranty")
        if "shipping_address" in kwargs:
            document.shipping_address = kwargs.get("shipping_address") or None
        if "shipping_name" in kwargs:
            document.shipping_name = kwargs.get("shipping_name") or None
        if "bill_from_name" in kwargs:
            document.bill_from_name = kwargs.get("bill_from_name") or None
        if "bill_from_address" in kwargs:
            document.bill_from_address = kwargs.get("bill_from_address") or None
        if "bill_from_gstin" in kwargs:
            document.bill_from_gstin = kwargs.get("bill_from_gstin") or None
        if "ship_from_name" in kwargs:
            document.ship_from_name = kwargs.get("ship_from_name") or None
        if "ship_from_address" in kwargs:
            document.ship_from_address = kwargs.get("ship_from_address") or None
        if "ship_from_gstin" in kwargs:
            document.ship_from_gstin = kwargs.get("ship_from_gstin") or None
        if "billing_name" in kwargs:
            document.billing_name = kwargs.get("billing_name") or None
        if "billing_address" in kwargs:
            document.billing_address = kwargs.get("billing_address") or None
        if "billing_gstin" in kwargs:
            document.billing_gstin = kwargs.get("billing_gstin") or None
        if "repeat_header" in kwargs:
            document.repeat_header = kwargs.get("repeat_header")
        document.save()
        document.items.all().delete()
        DocumentService.replace_items(document, items)

        applied_notes = kwargs.get("applied_credit_notes")
        if applied_notes is not None and document.type == 'INV':
            from documents.models import NoteAdjustment
            existing_adjs = {adj.note_id: adj for adj in document.note_adjustments_as_invoice.all()}
            new_note_ids = set()
            for item in applied_notes:
                try:
                    note_id = int(item.get('note_id'))
                    adj_amount = Decimal(str(item.get('amount', 0)))
                    if note_id and adj_amount > 0:
                        new_note_ids.add(note_id)
                        crn_note = Document.objects.filter(id=note_id, type__in=['CRN', 'DBN']).first()
                        if crn_note:
                            curr_adj = existing_adjs.get(note_id)
                            prev_alloc = curr_adj.amount if curr_adj else Decimal('0.00')
                            max_avail = crn_note.unadjusted_amount + prev_alloc
                            actual_adj = min(adj_amount, max_avail)
                            if curr_adj:
                                if curr_adj.amount != actual_adj:
                                    curr_adj.amount = actual_adj
                                    curr_adj.save()
                            else:
                                NoteAdjustment.objects.create(
                                    note=crn_note,
                                    invoice=document,
                                    amount=actual_adj,
                                    created_by=kwargs.get("created_by"),
                                    notes=f"Adjusted during invoice {document.number} update"
                                )
                except Exception:
                    pass
            for note_id, adj in existing_adjs.items():
                if note_id not in new_note_ids:
                    adj.delete()

        return document

    @staticmethod
    def replace_items(document, items):
        valid_items = [item for item in items if item.get("product_id") or item.get("name")]
        
        # Apportion discount prior to total calculation
        DocumentService.apportion_discount(document.discount_type, document.discount_value, valid_items)
        
        totals = TaxService.calculate_document_totals(valid_items, show_gst=document.show_gst)
        from inventory.models import Product
        from decimal import Decimal
        for item in valid_items:
            product_id = item.get("product_id")
            
            # Support Custom Line Items
            if not product_id:
                custom_product, _ = Product.objects.get_or_create(
                    sku="CUSTOM",
                    defaults={
                        "name": "Custom Line Item",
                        "tax_rate": Decimal("18.00"),
                        "selling_price": Decimal("0.00"),
                    }
                )
                product_id = custom_product.id
            
            item_name = item.get("name", "")
            item_description = item.get("description", "")
            part_number_val = item.get("part_number", "")
            
            # Fetch product HSN code if not explicitly provided
            hsn_val = item.get("hsn_code")
            if not hsn_val and product_id:
                try:
                    hsn_val = Product.objects.get(id=product_id).hsn_code or ""
                except Product.DoesNotExist:
                    pass

            line = TaxService.calculate_line(
                item.get("qty", 0),
                item.get("rate", 0),
                item.get("tax", 0) if document.show_gst else 0,
                item.get("discount", 0),
            )
            DocumentItem.objects.create(
                document=document,
                product_id=product_id,
                name=item_name,
                description=item_description,
                part_number=part_number_val,
                serial_number=item.get("serial_number", ""),
                has_warranty=item.get("has_warranty", False),
                model=item.get("model", ""),
                warranty_period=item.get("warranty_period", ""),
                warranty_start_date=item.get("warranty_start_date") or None,
                hsn_code=hsn_val,
                unit=item.get("unit"),
                quantity=to_decimal(item.get("qty", 0)),
                unit_price=to_decimal(item.get("rate", 0)),
                discount=to_decimal(item.get("discount", 0)),
                tax_rate=to_decimal(item.get("tax", 0)),
                tax_amount=line["tax_amount"],
                total=line["total"],
            )

        document.subtotal = totals["subtotal"]
        document.tax_total = totals["tax_total"]
        document.grand_total = totals["grand_total"]
        document.save(update_fields=["subtotal", "tax_total", "grand_total", "updated_at"])

        DocumentService.sync_document_prices_to_tracker(document)

    @staticmethod
    def _get_linked_tracker_orders(document):
        from tracker.models import Order as TrackerOrder
        from core.models import DocumentLink
        from django.contrib.contenttypes.models import ContentType
        from django.db.models import Q

        orders_by_id = {}
        try:
            doc_ct = ContentType.objects.get_for_model(Document)
            order_ct = ContentType.objects.get_for_model(TrackerOrder)
            links = DocumentLink.objects.filter(
                (Q(source_type=order_ct) & Q(target_type=doc_ct, target_id=str(document.id))) |
                (Q(target_type=order_ct) & Q(source_type=doc_ct, source_id=str(document.id)))
            ).exclude(link_type='excluded')
            for lk in links:
                ord_id = lk.source_id if lk.source_type == order_ct else lk.target_id
                matched = TrackerOrder.objects.filter(id=ord_id).first()
                if matched:
                    orders_by_id[str(matched.id)] = matched
        except Exception:
            pass

        try:
            fallback_order = document.tracker_order
            if fallback_order:
                orders_by_id[str(fallback_order.id)] = fallback_order
        except Exception:
            pass

        return list(orders_by_id.values())

    @staticmethod
    def sync_document_prices_to_tracker(document):
        """
        Sync filled unit_price (and GST %) from DocumentItem -> linked Tracker Product(s)
        whenever a document is saved. Only syncs items with unit_price > 0.
        """
        from decimal import ROUND_HALF_UP
        try:
            orders = DocumentService._get_linked_tracker_orders(document)
            if not orders:
                return

            doc_items = list(document.items.select_related('product').all().order_by('id'))
            if not doc_items:
                return

            for order in orders:
                tracker_products = list(order.products.all().order_by('sl_no', 'id'))
                if not tracker_products:
                    continue

                used_tp_ids = set()
                for idx, doc_item in enumerate(doc_items, start=1):
                    rate = to_decimal(doc_item.unit_price or 0)
                    doc_desc = (doc_item.description or '').strip()
                    if rate <= 0 and not doc_desc:
                        continue

                    item_name = (doc_item.name or (doc_item.product.name if doc_item.product else '')).strip().lower()
                    if not item_name:
                        continue

                    # Prefer exact name + sl_no match, otherwise first unused exact name match
                    matched_tp = None
                    for tp in tracker_products:
                        if tp.id in used_tp_ids:
                            continue
                        if (tp.item_name or '').strip().lower() == item_name and tp.sl_no == idx:
                            matched_tp = tp
                            break
                    if not matched_tp:
                        for tp in tracker_products:
                            if tp.id in used_tp_ids:
                                continue
                            if (tp.item_name or '').strip().lower() == item_name:
                                matched_tp = tp
                                break

                    if not matched_tp:
                        continue

                    used_tp_ids.add(matched_tp.id)
                    tp_update_fields = []
                    doc_desc = (doc_item.description or '').strip()
                    if doc_desc and not (matched_tp.description or '').strip():
                        matched_tp.description = doc_desc
                        tp_update_fields.append('description')

                    if rate > 0:
                        gst_pct = to_decimal(doc_item.tax_rate) if document.show_gst else to_decimal(matched_tp.gst_percentage or 18)
                        selling_inc = (rate * (Decimal('1.00') + gst_pct / Decimal('100.00'))).quantize(
                            Decimal('0.01'), rounding=ROUND_HALF_UP
                        )

                        if (
                            to_decimal(matched_tp.selling_price_ex_gst) != rate
                            or (document.show_gst and to_decimal(matched_tp.gst_percentage) != gst_pct)
                            or to_decimal(matched_tp.selling_price_inc_gst) != selling_inc
                        ):
                            matched_tp.selling_price_ex_gst = rate
                            if document.show_gst:
                                matched_tp.gst_percentage = gst_pct
                            matched_tp.selling_price_inc_gst = selling_inc
                            tp_update_fields.extend(['selling_price_ex_gst', 'gst_percentage', 'selling_price_inc_gst'])

                    if tp_update_fields:
                        tp_update_fields.append('updated_at')
                        matched_tp._skip_doc_sync = True
                        matched_tp.save(update_fields=list(dict.fromkeys(tp_update_fields)))
        except Exception:
            pass

    @staticmethod
    def sync_tracker_product_price_to_documents(tracker_product):
        """
        Sync filled selling_price_ex_gst (and gst_percentage) from Tracker Product ->
        matching DocumentItem(s) on all linked Documents, and recalculate document totals.
        """
        try:
            rate = to_decimal(tracker_product.selling_price_ex_gst or 0)
            mm = (tracker_product.make_or_model or '').strip()
            pdesc = (tracker_product.description or '').strip()
            desc_parts = []
            if mm and mm != '-':
                desc_parts.append(mm)
            if pdesc and pdesc != '-':
                if not desc_parts or desc_parts[0].lower() not in pdesc.lower():
                    desc_parts.append(pdesc)
            combined_desc = '\n'.join(desc_parts)

            if rate <= 0 and not combined_desc:
                return
            if not tracker_product.order_id:
                return

            from tracker.models import Order as TrackerOrder
            from core.models import DocumentLink
            from django.contrib.contenttypes.models import ContentType
            from django.db.models import Q

            order = tracker_product.order
            order_ct = ContentType.objects.get_for_model(TrackerOrder)
            doc_ct = ContentType.objects.get_for_model(Document)

            links = DocumentLink.objects.filter(
                (Q(source_type=order_ct, source_id=str(order.id)) & Q(target_type=doc_ct)) |
                (Q(target_type=order_ct, target_id=str(order.id)) & Q(source_type=doc_ct))
            ).exclude(link_type='excluded')

            doc_ids = set()
            for lk in links:
                did = lk.target_id if lk.source_type == order_ct else lk.source_id
                try:
                    doc_ids.add(int(did))
                except (TypeError, ValueError):
                    pass

            linked_docs = list(
                Document.objects.filter(
                    Q(id__in=doc_ids) |
                    Q(po_reference_number__iexact=order.order_number) |
                    Q(number__iexact=order.order_number)
                ).distinct()
            )
            if not linked_docs:
                return

            tp_name = (tracker_product.item_name or '').strip().lower()
            if not tp_name:
                return
            gst_pct = to_decimal(tracker_product.gst_percentage or 0)

            for doc in linked_docs:
                doc_items = list(doc.items.select_related('product').all().order_by('id'))
                if not doc_items:
                    continue

                # Match by exact name; if duplicates exist, prefer same sl_no position
                matching_items = [
                    (idx, it) for idx, it in enumerate(doc_items, start=1)
                    if (it.name or (it.product.name if it.product else '')).strip().lower() == tp_name
                ]
                if not matching_items:
                    continue

                pos_match = [it for idx, it in matching_items if idx == tracker_product.sl_no]
                targets = pos_match if pos_match else [it for _, it in matching_items]

                doc_changed = False
                for it in targets:
                    item_update_fields = []

                    # Sync blank description from Make/Model + Description
                    if combined_desc and not (it.description or '').strip():
                        it.description = combined_desc
                        item_update_fields.append('description')

                    if rate > 0:
                        new_tax_rate = gst_pct if doc.show_gst else to_decimal(it.tax_rate or 0)
                        new_discount = to_decimal(it.discount or 0)
                        if doc.discount_type == 'percentage' and to_decimal(doc.discount_value or 0) > 0:
                            new_discount = money(to_decimal(it.quantity) * rate * to_decimal(doc.discount_value) / Decimal('100.00'))

                        line = TaxService.calculate_line(
                            it.quantity,
                            rate,
                            new_tax_rate if doc.show_gst else 0,
                            new_discount,
                        )

                        if (
                            to_decimal(it.unit_price) != rate
                            or to_decimal(it.tax_rate) != new_tax_rate
                            or to_decimal(it.discount) != new_discount
                            or to_decimal(it.tax_amount) != line['tax_amount']
                            or to_decimal(it.total) != line['total']
                        ):
                            it.unit_price = rate
                            it.tax_rate = new_tax_rate
                            it.discount = new_discount
                            it.tax_amount = line['tax_amount']
                            it.total = line['total']
                            item_update_fields.extend(['unit_price', 'tax_rate', 'discount', 'tax_amount', 'total'])

                    if item_update_fields:
                        it.save(update_fields=list(dict.fromkeys(item_update_fields)))
                        if any(f in item_update_fields for f in ('unit_price', 'tax_rate', 'discount', 'tax_amount', 'total')):
                            doc_changed = True

                if doc_changed:
                    all_items = list(doc.items.all())
                    sub = sum(
                        (to_decimal(x.quantity) * to_decimal(x.unit_price) - to_decimal(x.discount))
                        for x in all_items
                    )
                    tax = sum(to_decimal(x.tax_amount) for x in all_items) if doc.show_gst else Decimal('0.00')
                    doc.subtotal = money(sub)
                    doc.tax_total = money(tax)
                    doc.grand_total = money(sub + tax)
                    doc.save(update_fields=['subtotal', 'tax_total', 'grand_total', 'updated_at'])
        except Exception:
            pass

    @staticmethod
    @transaction.atomic
    def convert_document(source_doc_id, target_type):
        source_doc = Document.objects.prefetch_related("items").get(id=source_doc_id)

        items = [
            {
                "product_id": item.product_id,
                "name": item.name,
                "description": item.description or "",
                "part_number": item.part_number or "",
                "hsn_code": item.hsn_code or "",
                "qty": str(item.quantity),
                "unit": item.unit,
                "rate": str(item.unit_price),
                "tax": str(item.tax_rate),
                "discount": str(item.discount),
                "discount_pct": "0.00",
                "serial_number": item.serial_number or "",
                "has_warranty": item.has_warranty,
                "model": item.model or "",
                "warranty_period": item.warranty_period or "",
                "warranty_start_date": item.warranty_start_date.strftime('%Y-%m-%d') if item.warranty_start_date else None,
            }
            for item in source_doc.items.all().order_by('id')
        ]

        return DocumentService.create_document(
            target_type,
            source_doc.contact_id,
            items,
            project_name=source_doc.project_name,
            site_address=source_doc.site_address,
            eway_bill=source_doc.eway_bill,
            discount_type=source_doc.discount_type,
            discount_value=source_doc.discount_value,
        )

    @staticmethod
    @transaction.atomic
    def approve_document(doc_id):
        doc = Document.objects.select_for_update().get(id=doc_id)
        if doc.status != "Approved":
            doc.status = "Approved"
            doc.save(update_fields=["status", "updated_at"])

        if doc.type == "INV":
            from inventory.models import StockTransaction
            from inventory.services import StockService
            if not StockTransaction.objects.filter(reference_document=doc.number).exists():
                for item in doc.items.select_related("product"):
                    if item.product_id:
                        StockService.create_transaction(
                            product_id=item.product_id,
                            transaction_type="OUT",
                            quantity=item.quantity,
                            reference_document=doc.number,
                        )

        if doc.type == "PRO":
            try:
                from tracker.models import Order as TrackerOrder, Product as TrackerProduct
                from core.models import DocumentLink
                from django.contrib.contenttypes.models import ContentType
                from django.db.models import Q

                order = doc.tracker_order
                if not order and doc.po_reference_number:
                    order = TrackerOrder.objects.filter(order_number__iexact=doc.po_reference_number.strip()).first()
                if not order and doc.project_name:
                    order = TrackerOrder.objects.filter(order_number__iexact=doc.project_name.strip()).first()
                if not order:
                    order = TrackerOrder.objects.filter(order_number__iexact=doc.number.strip()).first()

                # If no order exists in Tracker, auto-create one for this approved PI
                if not order:
                    candidate_num = (doc.po_reference_number or doc.number or "").strip()
                    if not candidate_num or TrackerOrder.objects.filter(order_number=candidate_num).exists():
                        candidate_num = doc.number
                    if TrackerOrder.objects.filter(order_number=candidate_num).exists():
                        candidate_num = f"{doc.number}-TRK"

                    cust_name = doc.contact.name if doc.contact else "Customer"
                    cust_phone = (doc.contact.phone if doc.contact else "") or "N/A"

                    order = TrackerOrder.objects.create(
                        order_number=candidate_num,
                        customer_name=cust_name,
                        customer_phone=cust_phone,
                        order_status='OPEN',
                        remark=f"Auto-created from Approved Proforma Invoice {doc.number}",
                        created_by=doc.created_by
                    )

                    sl_no = 1
                    for item in doc.items.all().order_by('id'):
                        qty = item.quantity if item.quantity else Decimal('1.00')
                        rate = item.unit_price if item.unit_price else Decimal('0.00')
                        tax_rate = item.tax_rate if item.tax_rate else Decimal('18.00')
                        total_inc = item.total if item.total else (qty * rate * (1 + tax_rate / Decimal('100.00')))
                        selling_inc = (total_inc / qty) if qty else rate

                        TrackerProduct.objects.create(
                            order=order,
                            sl_no=sl_no,
                            item_name=item.name or (item.product.name if item.product else f"Item {sl_no}"),
                            make_or_model=item.model or item.part_number or '',
                            description=item.description or '',
                            quantity=int(qty) if qty == int(qty) else max(1, int(qty)),
                            uom=item.unit or 'Pcs',
                            selling_price_ex_gst=rate,
                            gst_percentage=tax_rate,
                            selling_price_inc_gst=selling_inc,
                            customer_stage='PI_GIVEN',
                            created_by=doc.created_by
                        )
                        sl_no += 1

                # Create DocumentLink
                order_ct = ContentType.objects.get_for_model(order.__class__)
                doc_ct = ContentType.objects.get_for_model(doc.__class__)
                DocumentLink.objects.get_or_create(
                    source_type=order_ct,
                    source_id=str(order.id),
                    target_type=doc_ct,
                    target_id=str(doc.id),
                    defaults={'link_type': 'order_document'}
                )

                # Update products in this order to PI_GIVEN if they haven't progressed further
                doc_item_names = set(doc.items.exclude(name='').values_list('name', flat=True))
                prods_to_update = order.products.filter(
                    customer_stage__in=['', None, 'REQ_RECEIVED', 'QUOT_GIVEN', 'PO_RECEIVED']
                )
                if doc_item_names:
                    matching_prods = prods_to_update.filter(item_name__in=doc_item_names)
                    if matching_prods.exists():
                        matching_prods.update(customer_stage='PI_GIVEN')
                    else:
                        prods_to_update.update(customer_stage='PI_GIVEN')
                else:
                    prods_to_update.update(customer_stage='PI_GIVEN')
            except Exception as e:
                import logging
                logging.getLogger(__name__).exception("Failed to sync approved PI to tracker: %s", e)
        return doc


class DocumentBundleService:
    """
    Handles exporting and importing complete, exact document packages (.oddoc JSON bundles)
    across local and production environments without altering any fields, dates, or sequences.
    """

    @classmethod
    def export_document_bundle(cls, document_id):
        doc = Document.objects.select_related('contact').prefetch_related('items__product').get(id=document_id)
        
        items_data = []
        for it in doc.items.all().order_by('id'):
            items_data.append({
                'product_sku': it.product.sku if it.product else '',
                'product_name': it.product.name if it.product else it.name,
                'name': it.name or (it.product.name if it.product else ''),
                'description': it.description or '',
                'part_number': it.part_number or '',
                'serial_number': it.serial_number or '',
                'has_warranty': it.has_warranty,
                'model': it.model or '',
                'warranty_period': it.warranty_period or '',
                'warranty_start_date': it.warranty_start_date.isoformat() if it.warranty_start_date else None,
                'unit': it.unit or 'EA',
                'hsn_code': it.hsn_code or '',
                'quantity': str(it.quantity),
                'unit_price': str(it.unit_price),
                'discount': str(it.discount),
                'tax_rate': str(it.tax_rate),
                'tax_amount': str(it.tax_amount),
                'total': str(it.total),
            })

        bundle = {
            'oddoc_version': '1.0',
            'exported_at': timezone.now().isoformat(),
            'document': {
                'type': doc.type,
                'currency': doc.currency,
                'status': doc.status,
                'number': doc.number,
                'date': doc.date.isoformat() if doc.date else None,
                'project_name': doc.project_name,
                'site_address': doc.site_address,
                'eway_bill': doc.eway_bill,
                'eway_bill_date': doc.eway_bill_date.isoformat() if doc.eway_bill_date else None,
                'po_reference_number': doc.po_reference_number,
                'po_date': doc.po_date.isoformat() if doc.po_date else None,
                'place_of_supply': doc.place_of_supply,
                'quotation_asked_by': doc.quotation_asked_by,
                'transporter_details': doc.transporter_details,
                'vehicle_number': doc.vehicle_number,
                'transport_doc_no': doc.transport_doc_no,
                'transport_doc_date': doc.transport_doc_date.isoformat() if doc.transport_doc_date else None,
                'transport_reason': doc.transport_reason,
                'shipping_address': doc.shipping_address,
                'shipping_name': doc.shipping_name,
                'bill_from_name': doc.bill_from_name,
                'bill_from_address': doc.bill_from_address,
                'bill_from_gstin': doc.bill_from_gstin,
                'ship_from_name': doc.ship_from_name,
                'ship_from_address': doc.ship_from_address,
                'ship_from_gstin': doc.ship_from_gstin,
                'billing_name': doc.billing_name,
                'billing_address': doc.billing_address,
                'billing_gstin': doc.billing_gstin,
                'terms_and_conditions': doc.terms_and_conditions,
                'subtotal': str(doc.subtotal),
                'tax_total': str(doc.tax_total),
                'grand_total': str(doc.grand_total),
                'show_gst': doc.show_gst,
                'split_gst': doc.split_gst,
                'force_igst': doc.force_igst,
                'show_payment_summary': doc.show_payment_summary,
                'repeat_header': doc.repeat_header,
                'discount_type': doc.discount_type,
                'discount_value': str(doc.discount_value),
                'payment_milestones': doc.payment_milestones,
                'table_columns': doc.table_columns,
                'enable_warranty': doc.enable_warranty,
            },
            'contact': {
                'name': doc.contact.name,
                'contact_type': doc.contact.contact_type,
                'email': doc.contact.email,
                'phone': doc.contact.phone,
                'address': doc.contact.address,
                'gstin': doc.contact.gstin,
                'pan': doc.contact.pan,
            },
            'items': items_data
        }
        return bundle

    @classmethod
    @transaction.atomic
    def import_document_bundle(cls, bundle_data):
        from contacts.models import Contact
        from inventory.models import Product

        if not isinstance(bundle_data, dict) or 'document' not in bundle_data:
            raise ValueError("Invalid .oddoc package format.")

        doc_dict = bundle_data['document']
        contact_dict = bundle_data.get('contact', {})
        items_data = bundle_data.get('items', [])

        # 1. Resolve Contact (Match by GSTIN or Name)
        contact = None
        if contact_dict.get('gstin'):
            contact = Contact.objects.filter(gstin=contact_dict['gstin'].strip()).first()
        if not contact and contact_dict.get('name'):
            contact = Contact.objects.filter(name__iexact=contact_dict['name'].strip()).first()
        
        if not contact and contact_dict.get('name'):
            contact = Contact.objects.create(
                name=contact_dict['name'],
                contact_type=contact_dict.get('contact_type', 'Customer'),
                email=contact_dict.get('email') or None,
                phone=contact_dict.get('phone') or None,
                address=contact_dict.get('address') or None,
                gstin=contact_dict.get('gstin') or None,
                pan=contact_dict.get('pan') or None,
            )
        elif contact and contact_dict:
            updated_contact_fields = []
            for field in ('email', 'phone', 'address', 'gstin', 'pan'):
                if not getattr(contact, field) and contact_dict.get(field):
                    setattr(contact, field, contact_dict[field])
                    updated_contact_fields.append(field)
            if updated_contact_fields:
                contact.save(update_fields=updated_contact_fields)

        if not contact:
            raise ValueError("Could not create or resolve contact for this document.")

        # 2. Update or Create Document exactly as specified
        doc_num = doc_dict['number']
        doc, created = Document.objects.update_or_create(
            number=doc_num,
            defaults={
                'type': doc_dict.get('type', 'INV'),
                'currency': doc_dict.get('currency', 'INR'),
                'status': doc_dict.get('status', 'Draft'),
                'date': doc_dict.get('date') or timezone.localdate(),
                'contact': contact,
                'project_name': doc_dict.get('project_name'),
                'site_address': doc_dict.get('site_address'),
                'eway_bill': doc_dict.get('eway_bill'),
                'eway_bill_date': doc_dict.get('eway_bill_date'),
                'po_reference_number': doc_dict.get('po_reference_number'),
                'po_date': doc_dict.get('po_date'),
                'place_of_supply': doc_dict.get('place_of_supply', '21-Odisha'),
                'quotation_asked_by': doc_dict.get('quotation_asked_by'),
                'transporter_details': doc_dict.get('transporter_details', 'Local Transportation'),
                'vehicle_number': doc_dict.get('vehicle_number'),
                'transport_doc_no': doc_dict.get('transport_doc_no'),
                'transport_doc_date': doc_dict.get('transport_doc_date'),
                'transport_reason': doc_dict.get('transport_reason'),
                'shipping_address': doc_dict.get('shipping_address'),
                'shipping_name': doc_dict.get('shipping_name'),
                'bill_from_name': doc_dict.get('bill_from_name'),
                'bill_from_address': doc_dict.get('bill_from_address'),
                'bill_from_gstin': doc_dict.get('bill_from_gstin'),
                'ship_from_name': doc_dict.get('ship_from_name'),
                'ship_from_address': doc_dict.get('ship_from_address'),
                'ship_from_gstin': doc_dict.get('ship_from_gstin'),
                'billing_name': doc_dict.get('billing_name'),
                'billing_address': doc_dict.get('billing_address'),
                'billing_gstin': doc_dict.get('billing_gstin'),
                'terms_and_conditions': doc_dict.get('terms_and_conditions'),
                'subtotal': Decimal(str(doc_dict.get('subtotal', '0.00'))),
                'tax_total': Decimal(str(doc_dict.get('tax_total', '0.00'))),
                'grand_total': Decimal(str(doc_dict.get('grand_total', '0.00'))),
                'show_gst': doc_dict.get('show_gst', False),
                'split_gst': doc_dict.get('split_gst', False),
                'force_igst': doc_dict.get('force_igst', False),
                'show_payment_summary': doc_dict.get('show_payment_summary', True),
                'repeat_header': doc_dict.get('repeat_header', True),
                'discount_type': doc_dict.get('discount_type', 'none'),
                'discount_value': Decimal(str(doc_dict.get('discount_value', '0.00'))),
                'payment_milestones': doc_dict.get('payment_milestones'),
                'table_columns': doc_dict.get('table_columns'),
                'enable_warranty': doc_dict.get('enable_warranty', False),
            }
        )

        # 3. Replace Line Items cleanly
        doc.items.all().delete()

        for it in items_data:
            # Resolve Product by SKU or Name
            prod = None
            sku = (it.get('product_sku') or '').strip()
            name = (it.get('product_name') or it.get('name') or '').strip()
            if sku:
                prod = Product.objects.filter(sku=sku).first()
            if not prod and name:
                prod = Product.objects.filter(name__iexact=name).first()
            if not prod:
                import uuid
                prod = Product.objects.create(
                    name=name or 'Imported Product',
                    sku=sku or f"SKU-{uuid.uuid4().hex[:10].upper()}",
                    selling_price=Decimal(str(it.get('unit_price', '0.00'))),
                    unit=it.get('unit', 'EA'),
                    tax_rate=Decimal(str(it.get('tax_rate', '18.00'))),
                    hsn_code=it.get('hsn_code', '')
                )

            DocumentItem.objects.create(
                document=doc,
                product=prod,
                name=it.get('name') or prod.name,
                description=it.get('description', ''),
                part_number=it.get('part_number', ''),
                serial_number=it.get('serial_number', ''),
                has_warranty=it.get('has_warranty', False),
                model=it.get('model', ''),
                warranty_period=it.get('warranty_period', ''),
                warranty_start_date=it.get('warranty_start_date') or None,
                unit=it.get('unit', 'EA'),
                hsn_code=it.get('hsn_code', ''),
                quantity=Decimal(str(it.get('quantity', '1.00'))),
                unit_price=Decimal(str(it.get('unit_price', '0.00'))),
                discount=Decimal(str(it.get('discount', '0.00'))),
                tax_rate=Decimal(str(it.get('tax_rate', '18.00'))),
                tax_amount=Decimal(str(it.get('tax_amount', '0.00'))),
                total=Decimal(str(it.get('total', '0.00'))),
            )

        NumberingService.bump_sequence(doc.type, used_number=doc.number)
        return doc, created


class EWayBillService:
    @classmethod
    def generate_nic_json(cls, doc, custom_distance=None, vehicle_number=None, transporter_id=None, from_pincode=None, to_pincode=None):
        """
        Generates the standard Indian NIC E-Way Bill bulk upload JSON (version 1.0.0421).
        Compliant with the official schema for https://ewaybillgst.gov.in.
        Note: When distance is 0, the Government E-Way Bill portal automatically
        calculates the exact PIN-to-PIN road distance using fromPincode and toPincode.
        """
        import re
        from config.models import CompanyProfile
        company = CompanyProfile.objects.first()

        from_gstin = (company.gstin if company else '') or '21AAAC0000A1Z5'
        from_name = (company.name if company else 'ODtech Solutions')
        from_state_code = int(from_gstin[:2]) if len(from_gstin) >= 2 and from_gstin[:2].isdigit() else 21

        # Attempt detecting dispatch PIN code
        from_pin_val = 753011
        if from_pincode and str(from_pincode).strip().isdigit() and len(str(from_pincode).strip()) == 6:
            from_pin_val = int(str(from_pincode).strip())
        else:
            ship_addr = getattr(doc, 'ship_from_address', '') or getattr(doc, 'bill_from_address', '') or (company.header_address if company else '')
            if ship_addr:
                pin_match = re.search(r'\b[1-9][0-9]{5}\b', ship_addr)
                if pin_match:
                    from_pin_val = int(pin_match.group(0))

        contact = doc.contact
        to_gstin = (contact.gstin or 'URP').upper()
        to_name = contact.name
        to_state_code = int(to_gstin[:2]) if len(to_gstin) >= 2 and to_gstin[:2].isdigit() else from_state_code

        # Attempt detecting destination PIN code
        to_pin_val = 754001
        if to_pincode and str(to_pincode).strip().isdigit() and len(str(to_pincode).strip()) == 6:
            to_pin_val = int(str(to_pincode).strip())
        else:
            dest_addr = getattr(doc, 'shipping_address', '') or getattr(doc, 'billing_address', '') or (contact.address if contact else '')
            if dest_addr:
                pin_match = re.search(r'\b[1-9][0-9]{5}\b', dest_addr)
                if pin_match:
                    to_pin_val = int(pin_match.group(0))

        doc_type_map = {
            'INV': 'INV',
            'CHL': 'CHL',
            'PRO': 'INV',
            'CRN': 'CNT',
            'DBN': 'DBT',
        }
        nic_doc_type = doc_type_map.get(doc.type, 'INV')
        sub_supply_type = "1" if doc.type in ['INV', 'PRO'] else "8"

        veh_no = (vehicle_number or doc.vehicle_number or '').replace(' ', '').replace('-', '').upper()
        trans_doc = doc.transport_doc_no or doc.eway_bill or ''
        trans_name = doc.transporter_details or 'Direct Transport'
        trans_id = (transporter_id or '').strip().upper()

        # Distance logic:
        # If custom_distance is '0', 0, None, '', or 'auto', distance = 0 (auto-calculated by eway portal via PIN codes)
        if custom_distance in (None, '', '0', 0, 'auto'):
            distance = 0
        else:
            try:
                distance = int(float(str(custom_distance).strip()))
            except (ValueError, TypeError):
                distance = 0

        is_interstate = (from_state_code != to_state_code) or doc.force_igst
        items_list = []
        tot_taxable = 0.0
        tot_cgst = 0.0
        tot_sgst = 0.0
        tot_igst = 0.0

        for idx, item in enumerate(doc.items.select_related('product').all(), 1):
            hsn = (item.product.hsn_code if item.product else getattr(item, 'hsn_code', '')) or '8515'
            hsn_num = int(''.join(filter(str.isdigit, str(hsn))) or 8515)
            taxable = float(item.total)
            rate = float(item.tax_rate)

            if is_interstate:
                cgst_r = 0.0
                sgst_r = 0.0
                igst_r = rate
                cgst_v = 0.0
                sgst_v = 0.0
                igst_v = round(taxable * (rate / 100.0), 2)
            else:
                cgst_r = rate / 2.0
                sgst_r = rate / 2.0
                igst_r = 0.0
                cgst_v = round(taxable * (cgst_r / 100.0), 2)
                sgst_v = round(taxable * (sgst_r / 100.0), 2)
                igst_v = 0.0

            tot_taxable += taxable
            tot_cgst += cgst_v
            tot_sgst += sgst_v
            tot_igst += igst_v

            items_list.append({
                "itemNo": idx,
                "productName": item.product.name if item.product else (item.name or "Industrial Product"),
                "productDesc": (item.description or item.name or "")[:100],
                "hsnCode": hsn_num,
                "quantity": float(item.quantity),
                "qtyUnit": (item.unit or "NOS").upper()[:3],
                "taxableAmount": round(taxable, 2),
                "sgstRate": cgst_r,
                "cgstRate": sgst_r,
                "igstRate": igst_r,
                "cessRate": 0.0,
                "cessNonAdvol": 0.0
            })

        tot_inv_val = round(tot_taxable + tot_cgst + tot_sgst + tot_igst, 2)

        bill_data = {
            "userGstin": from_gstin,
            "supplyType": "O",
            "subSupplyType": sub_supply_type,
            "subSupplyDesc": "Commercial Outward Supply" if sub_supply_type == "1" else "Delivery Challan Movement",
            "docType": nic_doc_type,
            "docNo": doc.number,
            "docDate": doc.date.strftime("%d/%m/%Y"),
            "transType": "1",
            "fromGstin": from_gstin,
            "fromTrdName": from_name,
            "fromAddr1": (company.header_address.split('\n')[0] if company and company.header_address else "Industrial Area")[:50],
            "fromAddr2": "",
            "fromPlace": "Bhubaneswar",
            "fromPincode": from_pin_val,
            "actFromStateCode": from_state_code,
            "fromStateCode": from_state_code,
            "toGstin": to_gstin,
            "toTrdName": to_name[:100],
            "toAddr1": (contact.address.split('\n')[0] if contact.address else "Customer Premises")[:50],
            "toAddr2": "",
            "toPlace": (contact.address.split(',')[-2].strip() if contact.address and len(contact.address.split(',')) > 1 else "Destination")[:50],
            "toPincode": to_pin_val,
            "actToStateCode": to_state_code,
            "toStateCode": to_state_code,
            "totalValue": round(tot_taxable, 2),
            "cgstValue": round(tot_cgst, 2),
            "sgstValue": round(tot_sgst, 2),
            "igstValue": round(tot_igst, 2),
            "cessValue": 0.0,
            "totInvValue": tot_inv_val,
            "transMode": "1",
            "transDistance": int(distance),
            "transporterName": trans_name[:100],
            "transporterId": trans_id,
            "transDocNo": trans_doc,
            "transDocDate": (doc.transport_doc_date or doc.date).strftime("%d/%m/%Y"),
            "vehicleNo": veh_no,
            "vehicleType": "R",
            "itemList": items_list
        }

        return {
            "version": "1.0.0421",
            "billLists": [bill_data]
        }


class TrackingService:
    CARRIERS = {
        'BLUEDART': {
            'name': 'Blue Dart Express',
            'url_template': 'https://www.bluedart.com/tracking?trackNumber={awb}',
            'category': 'Courier'
        },
        'DELHIVERY': {
            'name': 'Delhivery (Package / Express)',
            'url_template': 'https://www.delhivery.com/track-v2/package/{awb}',
            'category': 'Courier'
        },
        'DELHIVERY_LR': {
            'name': 'Delhivery Freight (LR / Cargo)',
            'url_template': 'https://www.delhivery.com/track-v2/lr/{awb}',
            'category': 'Heavy Freight / Cargo'
        },
        'DTDC': {
            'name': 'DTDC Courier',
            'url_template': 'https://www.dtdc.in/tracking/tracking_results.asp?Ttype=awb_no&strCnno={awb}',
            'category': 'Courier'
        },
        'TRACKON': {
            'name': 'Trackon Couriers',
            'url_template': 'http://trackon.in/Tracking/TrackingResult?awbNo={awb}',
            'category': 'Courier'
        },
        'VRL': {
            'name': 'VRL Logistics',
            'url_template': 'https://www.vrlgroup.in/track_consignment.aspx?lrno={awb}',
            'category': 'Heavy Freight / Road'
        },
        'TCI': {
            'name': 'TCI Express',
            'url_template': 'https://www.tciexpress.in/tracking.aspx?dkt={awb}',
            'category': 'Heavy Freight / Road'
        },
        'GATI': {
            'name': 'Gati-KWE',
            'url_template': 'https://www.gati.com/track/?dkt={awb}',
            'category': 'Heavy Freight / Road'
        },
        'SPEEDPOST': {
            'name': 'India Post Speed Post',
            'url_template': 'https://www.indiapost.gov.in/_layouts/15/dpt.cept.tracking/trackconsignment.aspx',
            'category': 'Postal'
        },
        'CUSTOM': {
            'name': 'Custom / Direct Tracking URL',
            'url_template': '',
            'category': 'Direct Link'
        },
        'OTHER': {
            'name': 'Other / Local Transporter',
            'url_template': '',
            'category': 'Road Freight'
        }
    }

    @classmethod
    def get_tracking_url(cls, carrier_code, awb_number, custom_url=None):
        if custom_url and str(custom_url).strip():
            c_url = str(custom_url).strip()
            if not c_url.startswith(('http://', 'https://')):
                c_url = 'https://' + c_url
            return c_url

        if not awb_number:
            return ''
        awb = str(awb_number).strip().replace(' ', '')
        if not awb:
            return ''

        # If user pasted a full tracking link directly
        if awb.startswith('http://') or awb.startswith('https://'):
            return awb

        code = (carrier_code or '').upper().strip()

        # Intelligent Delhivery routing: auto-route between LR (e.g. 314773331) and Package (e.g. 25732810091335)
        if code in ('DELHIVERY', 'DELHIVERY_LR'):
            clean_awb = awb.upper().replace('LR:', '').replace('LR-', '').replace('LR', '').strip()
            # If explicit LR code or docket length <= 10 digits (standard Delhivery LR is 9-10 digits)
            if code == 'DELHIVERY_LR' or 'LR' in awb.upper() or (clean_awb.isdigit() and len(clean_awb) <= 10):
                return f'https://www.delhivery.com/track-v2/lr/{clean_awb}'
            else:
                return f'https://www.delhivery.com/track-v2/package/{clean_awb}'

        carrier_info = cls.CARRIERS.get(code)
        if carrier_info and carrier_info['url_template']:
            return carrier_info['url_template'].format(awb=awb)
        return ''

