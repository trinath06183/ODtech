from decimal import Decimal
from django.conf import settings
from django.shortcuts import render, get_object_or_404, redirect
from django.http import HttpResponse, JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.contrib import messages
from django.core.paginator import Paginator
from django.template.loader import render_to_string
from django.db.models import Q, Sum, Count, F, DecimalField
from .models import Document, DocumentItem, InstallationCertificate, TrainingCertificate
from .services import DocumentService, PDFService, NumberingService
from core.decorators import login_required, require_permission
from inventory.models import Product
from contacts.models import Contact
from config.models import CompanyProfile
from django.views.decorators.http import require_POST
import json
import re

# ─── Offline Document Generator ───────────────────────────────────────────────
def offline_document_view(request):
    """Standalone offline document generator - works without server connection via PWA cache."""
    return render(request, 'documents/document_offline.html')

# ─── Document Bundle Export (.oddoc) ──────────────────────────────────────────
import zipfile, io
from django.views.decorators.csrf import csrf_exempt

@require_permission('DOCUMENTS', 'read')
def export_document_bundle_view(request, document_id):
    """Export a document as a .oddoc bundle (zip containing full document.json)."""
    import json as _json
    from django.core.serializers.json import DjangoJSONEncoder
    from .services import DocumentBundleService

    doc = get_object_or_404(Document, id=document_id)
    payload = DocumentBundleService.export_document_bundle(doc.id)
    json_bytes = _json.dumps(payload, indent=2, cls=DjangoJSONEncoder).encode('utf-8')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        zf.writestr('document.json', json_bytes)
    buf.seek(0)
    safe_number = doc.number.replace('/', '-').replace(' ', '_')
    response = HttpResponse(buf.read(), content_type='application/octet-stream')
    response['Content-Disposition'] = f'attachment; filename="{safe_number}.oddoc"'
    return response


@require_permission('DOCUMENTS', 'write')
def import_document_bundle_view(request):
    """Import a .oddoc bundle file (ZIP or JSON) and save the document to the database."""
    import json as _json
    if request.method != 'POST':
        return redirect('document_list')

    uploaded = request.FILES.get('oddoc_file') or request.FILES.get('bundle_file')
    if not uploaded:
        messages.error(request, 'No file uploaded.')
        return redirect('document_list')

    try:
        raw_bytes = uploaded.read()
        buf = io.BytesIO(raw_bytes)
        if zipfile.is_zipfile(buf):
            buf.seek(0)
            with zipfile.ZipFile(buf, 'r') as zf:
                with zf.open('document.json') as jf:
                    payload = _json.load(jf)
        else:
            payload = _json.loads(raw_bytes.decode('utf-8'))

        # Normalize payloads exported from the simplified ZIP format
        if isinstance(payload, dict) and isinstance(payload.get('document'), dict):
            if 'items' not in payload and 'items' in payload['document']:
                payload['items'] = payload['document'].get('items', [])
            if 'contact' not in payload and payload['document'].get('contact_name'):
                payload['contact'] = {'name': payload['document']['contact_name']}

        from .services import DocumentBundleService
        doc, created = DocumentBundleService.import_document_bundle(payload)
        action_label = 'imported' if created else 'updated'
        messages.success(request, f"Document {doc.number} {action_label} successfully!")
    except Exception as e:
        messages.error(request, f'Failed to import bundle: {e}')

    return redirect('document_list')


def attach_linked_documents(documents):
    """
    Batch fetches and attaches linked documents (INV, QTN, DC, PO, PI, etc.)
    to each Document instance in the provided list/page to prevent N+1 queries.
    """
    if not documents:
        return

    from collections import defaultdict
    from django.contrib.contenttypes.models import ContentType
    from core.models import DocumentLink

    doc_ids = [d.id for d in documents if getattr(d, 'id', None)]
    if not doc_ids:
        return

    doc_id_strs = [str(did) for did in doc_ids]
    doc_ct = ContentType.objects.get_for_model(Document)
    adj = defaultdict(set)

    # 1. Direct source_document and converted_documents relationships
    source_pairs = Document.objects.filter(
        Q(id__in=doc_ids, source_document__isnull=False) |
        Q(source_document_id__in=doc_ids)
    ).values_list('id', 'source_document_id')

    for d_id, src_id in source_pairs:
        if src_id:
            adj[d_id].add(src_id)
            adj[src_id].add(d_id)

    # 2. Multi-hop full graph expansion (BFS loop up to 4 hops across DocumentLink, source_document, and PO refs)
    all_known_ids = set(doc_ids)
    current_frontier = set(doc_ids)

    for _ in range(4):
        if not current_frontier:
            break
        frontier_strs = [str(fid) for fid in current_frontier]
        frontier_ints = [fid for fid in current_frontier]

        new_found_ids = set()

        # A. Expand DocumentLink
        links = DocumentLink.objects.filter(
            (Q(source_type=doc_ct, source_id__in=frontier_strs) | Q(target_type=doc_ct, target_id__in=frontier_strs))
        ).exclude(link_type='excluded').values_list('source_id', 'target_id')

        for s_id, t_id in links:
            try:
                s_int = int(s_id)
                t_int = int(t_id)
                adj[s_int].add(t_int)
                adj[t_int].add(s_int)
                if s_int not in all_known_ids:
                    new_found_ids.add(s_int)
                if t_int not in all_known_ids:
                    new_found_ids.add(t_int)
            except (ValueError, TypeError):
                continue

        # B. Expand source_document relationships
        src_pairs = Document.objects.filter(
            Q(id__in=frontier_ints, source_document__isnull=False) |
            Q(source_document_id__in=frontier_ints)
        ).values_list('id', 'source_document_id')

        for d_id, src_id in src_pairs:
            if src_id:
                adj[d_id].add(src_id)
                adj[src_id].add(d_id)
                if d_id not in all_known_ids:
                    new_found_ids.add(d_id)
                if src_id not in all_known_ids:
                    new_found_ids.add(src_id)

        # C. Expand matching PO reference numbers across frontier
        frontier_docs = Document.objects.filter(id__in=frontier_ints).values_list('id', 'number', 'po_reference_number')
        f_numbers = [num.strip() for _, num, _ in frontier_docs if num and num.strip()]
        f_po_refs = [ref.strip() for _, _, ref in frontier_docs if ref and ref.strip()]

        if f_po_refs:
            po_matches = Document.objects.filter(number__in=f_po_refs).values_list('id', 'number')
            po_dict = {p_num.strip(): p_id for p_id, p_num in po_matches}
            for doc_id_val, _, ref_val in frontier_docs:
                clean_ref = (ref_val or '').strip()
                if clean_ref in po_dict:
                    p_id = po_dict[clean_ref]
                    adj[doc_id_val].add(p_id)
                    adj[p_id].add(doc_id_val)
                    if p_id not in all_known_ids:
                        new_found_ids.add(p_id)

        if f_numbers:
            matching_ref_docs = Document.objects.filter(po_reference_number__in=f_numbers).values_list('id', 'po_reference_number')
            for mrd_id, mrd_ref in matching_ref_docs:
                clean_ref = (mrd_ref or '').strip()
                for doc_id_val, num_val, _ in frontier_docs:
                    if (num_val or '').strip() == clean_ref:
                        adj[doc_id_val].add(mrd_id)
                        adj[mrd_id].add(doc_id_val)
                        if mrd_id not in all_known_ids:
                            new_found_ids.add(mrd_id)

        all_known_ids.update(new_found_ids)
        current_frontier = new_found_ids

    # 5. Connected components traversal for each doc
    all_needed_ids = set()
    doc_to_linked_ids = {}
    for d in documents:
        visited = set()
        queue = [d.id]
        while queue:
            curr = queue.pop(0)
            if curr not in visited:
                visited.add(curr)
                for neighbor in adj.get(curr, []):
                    if neighbor not in visited:
                        queue.append(neighbor)
        linked_for_d = visited - {d.id}
        doc_to_linked_ids[d.id] = linked_for_d
        all_needed_ids.update(linked_for_d)

    # 6. Fetch all linked documents in one efficient query
    if all_needed_ids:
        linked_docs_qs = Document.objects.filter(id__in=all_needed_ids).only(
            'id', 'number', 'type', 'status', 'grand_total', 'date'
        )
        linked_docs_by_id = {ld.id: ld for ld in linked_docs_qs}
    else:
        linked_docs_by_id = {}

    # 7. Fetch all EDMS documents linked across the entire connected component
    edms_ct = ContentType.objects.filter(app_label='edms', model='edmsdocument').first()
    all_all_known_strs = [str(did) for did in (all_known_ids | all_needed_ids)]
    doc_to_edms_objs = defaultdict(list)

    if edms_ct and all_all_known_strs:
        from edms.models import EDMSDocument
        edms_links = DocumentLink.objects.filter(
            (Q(source_type=doc_ct, source_id__in=all_all_known_strs, target_type=edms_ct) |
             Q(target_type=doc_ct, target_id__in=all_all_known_strs, source_type=edms_ct))
        ).exclude(link_type='excluded').values_list('source_id', 'target_id', 'source_type_id')

        edms_uuid_to_doc_id = defaultdict(set)
        edms_needed_uuids = set()

        for s_id, t_id, s_type_id in edms_links:
            if s_type_id == edms_ct.id:
                edms_uuid = s_id
                try:
                    d_id_int = int(t_id)
                    edms_uuid_to_doc_id[edms_uuid].add(d_id_int)
                    edms_needed_uuids.add(edms_uuid)
                except (ValueError, TypeError):
                    pass
            else:
                edms_uuid = t_id
                try:
                    d_id_int = int(s_id)
                    edms_uuid_to_doc_id[edms_uuid].add(d_id_int)
                    edms_needed_uuids.add(edms_uuid)
                except (ValueError, TypeError):
                    pass

        if edms_needed_uuids:
            edms_docs = EDMSDocument.objects.filter(id__in=edms_needed_uuids).only('id', 'title', 'document_id')
            edms_by_uuid = {str(ed.id): ed for ed in edms_docs}

            # Map EDMS docs to all documents in their connected component
            for edms_uuid, connected_dids in edms_uuid_to_doc_id.items():
                ed_obj = edms_by_uuid.get(edms_uuid)
                if not ed_obj:
                    continue
                for d in documents:
                    doc_component = doc_to_linked_ids.get(d.id, set()) | {d.id}
                    if doc_component & connected_dids:
                        if ed_obj not in doc_to_edms_objs[d.id]:
                            doc_to_edms_objs[d.id].append(ed_obj)

    type_order = {'QTN': 1, 'PRO': 2, 'PO': 3, 'CHL': 4, 'INV': 5, 'DBN': 6, 'CRN': 7}

    for d in documents:
        linked_ids = doc_to_linked_ids.get(d.id, set())
        linked_objs = [linked_docs_by_id[lid] for lid in linked_ids if lid in linked_docs_by_id]
        # Sort by business lifecycle order, then date, then ID
        linked_objs.sort(key=lambda x: (type_order.get(x.type, 99), x.date or timezone.now().date(), x.id))
        d.linked_docs_list = linked_objs
        d.linked_edms_list = doc_to_edms_objs.get(d.id, [])

        # Check if PO reference is already represented in linked_objs
        po_ref = (getattr(d, 'po_reference_number', '') or '').strip()
        if po_ref:
            has_matching_po = any(
                (lo.number.strip() == po_ref) or (lo.type == 'PO' and lo.number.strip() == po_ref)
                for lo in linked_objs
            )
            d.unmatched_po_ref = None if has_matching_po else po_ref
        else:
            d.unmatched_po_ref = None


# ─── Document List ────────────────────────────────────────────────────────────
@require_permission('DOCUMENTS', 'read')
def document_list(request):

    doc_types = request.GET.getlist('type')
    doc_types = [t for t in doc_types if t]
    query = request.GET.get('q', '').strip()
    date_from = request.GET.get('date_from', '')
    date_to = request.GET.get('date_to', '')
    sort_by = request.GET.get('sort_by', '-date')

    qs = Document.objects.select_related('contact')
    if doc_types:
        qs = qs.filter(type__in=doc_types)

    if query:
        # Find categories of products matching the query to show similar products
        matching_categories = list(Product.objects.filter(
            Q(name__icontains=query) | Q(sku__icontains=query) | Q(description__icontains=query)
        ).exclude(category__isnull=True).exclude(category='').values_list('category', flat=True).distinct())

        qs = qs.filter(
            Q(number__icontains=query) |
            Q(contact__name__icontains=query) |
            Q(po_reference_number__icontains=query) |
            Q(source_document__number__icontains=query) |
            Q(converted_documents__number__icontains=query) |
            Q(items__product__name__icontains=query) |
            Q(items__product__sku__icontains=query) |
            Q(items__product__description__icontains=query) |
            Q(items__name__icontains=query) |
            Q(items__description__icontains=query) |
            Q(items__product__category__in=matching_categories) |
            Q(items__product__category__icontains=query)
        ).distinct()

    if date_from:
        qs = qs.filter(date__gte=date_from)
    if date_to:
        qs = qs.filter(date__lte=date_to)

    allowed_sorts = ['date', '-date', 'grand_total', '-grand_total', '-id', 'type', '-type', 'contact__name', '-contact__name', 'status', '-status']
    if sort_by not in allowed_sorts:
        sort_by = '-date'
    qs = qs.order_by(sort_by)


    type_counts = dict(Document.objects.values('type').annotate(c=Count('id')).values_list('type', 'c'))

    stats = [
        {'type': 'QTN', 'label': 'Quotations',        'count': type_counts.get('QTN', 0)},
        {'type': 'PRO', 'label': 'Proforma Invoices', 'count': type_counts.get('PRO', 0)},
        {'type': 'INV', 'label': 'Invoices',          'count': type_counts.get('INV', 0)},
        {'type': 'PO',  'label': 'Purchase Orders',   'count': type_counts.get('PO', 0)},
        {'type': 'CHL', 'label': 'Challans',          'count': type_counts.get('CHL', 0)},
        {'type': 'DBN', 'label': 'Debit Notes',       'count': type_counts.get('DBN', 0)},
        {'type': 'CRN', 'label': 'Credit Notes',      'count': type_counts.get('CRN', 0)},
    ]
    filters = [
        {'type': 'QTN', 'label': 'Quotations'},
        {'type': 'PRO', 'label': 'Proforma Invoices'},
        {'type': 'INV', 'label': 'Invoices'},
        {'type': 'PO',  'label': 'Purchase Orders'},
        {'type': 'CHL', 'label': 'Challans'},
        {'type': 'DBN', 'label': 'Debit Notes'},
        {'type': 'CRN', 'label': 'Credit Notes'},
    ]

    # Suggestions for autocomplete
    recent_doc_numbers = list(Document.objects.values_list('number', flat=True).order_by('-id')[:10])
    recent_customer_names = list(Contact.objects.filter(contact_type__in=['Customer', 'Both']).values_list('name', flat=True).order_by('name')[:10])
    recent_product_names = list(Product.objects.values_list('name', flat=True).order_by('name')[:10])
    suggestions = sorted(list(set(recent_doc_numbers + recent_customer_names + recent_product_names)))

    company = CompanyProfile.objects.first()
    page_num = request.GET.get('page', 1)
    total_count = qs.count()
    try:
        # Compute exact INR converted sum across all documents in filtered queryset
        total_sum = sum((d.grand_total_inr for d in qs), Decimal('0'))
    except Exception:
        total_sum = Decimal('0')

    from payments.models import Payment
    try:
        total_paid = Payment.objects.filter(
            document_ref__in=qs.values('number')
        ).aggregate(t=Sum('amount'))['t'] or Decimal('0')
    except Exception:
        total_paid = Decimal('0')
    total_remaining = max(Decimal('0'), total_sum - total_paid)
    total_paid_percentage = round((float(total_paid) / float(total_sum) * 100), 1) if total_sum and total_sum > 0 else 0.0

    paginator = Paginator(qs, 30)
    page_obj = paginator.get_page(page_num)

    # Batch attach payment data for the current page
    doc_numbers = [d.number for d in page_obj if d.number]
    if doc_numbers:
        direct_payments = Payment.objects.filter(
            document_ref__in=doc_numbers
        ).values('document_ref').annotate(t=Sum('amount'))
        payment_map = {p['document_ref']: (p['t'] or Decimal('0')) for p in direct_payments}
        for d in page_obj:
            if d.number in payment_map:
                d._cached_amount_paid = payment_map[d.number]

    # Batch attach linked documents data for the current page
    attach_linked_documents(page_obj)

    # AJAX request — return only rows HTML + pagination metadata
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        rows_html = render_to_string(
            'documents/partials/document_rows.html',
            {'documents': page_obj, 'company': company, 'request': request},
            request=request,
        )
        return JsonResponse({
            'html': rows_html,
            'has_next': page_obj.has_next(),
            'next_page': page_obj.next_page_number() if page_obj.has_next() else None,
        })

    return render(request, 'documents/document_list.html', {
        'documents': page_obj,
        'total_count': total_count,
        'total_sum': total_sum,
        'total_paid': total_paid,
        'total_remaining': total_remaining,
        'total_paid_percentage': total_paid_percentage,
        'stats': stats,
        'filters': filters,
        'current_types': doc_types,
        'query': query,
        'date_from': date_from,
        'date_to': date_to,
        'sort_by': sort_by,
        'suggestions': suggestions,
        'company': company,
        'has_next': page_obj.has_next(),
        'next_page': 2 if page_obj.has_next() else '',
    })


# ─── Preview (wrapper UI page) ────────────────────────────────────────────────
@require_permission('DOCUMENTS', 'read')
def document_preview(request, document_id):
    doc = get_object_or_404(
        Document.objects.select_related('contact', 'source_document')
                        .prefetch_related('items__product', 'converted_documents'),
        id=document_id,
    )
    full_html = PDFService.render_html(doc, request=request)

    # Extract only the <body> content so we don't embed a full HTML doc inside the ERP page
    import re
    body_match = re.search(r'<body[^>]*>(.*?)</body>', full_html, re.DOTALL)
    # Also extract <style> from head so document styles are preserved
    style_match = re.findall(r'<style[^>]*>(.*?)</style>', full_html, re.DOTALL)
    style_block = '<style>' + '\n'.join(style_match) + '</style>' if style_match else ''
    preview_html = style_block + (body_match.group(1) if body_match else full_html)

    total_paid = doc.amount_paid
    balance_due = doc.balance_due
    paid_percentage = doc.payment_percentage

    # ── Previous / Next navigation (same doc type, ordered by id) ────────────
    prev_doc = Document.objects.filter(type=doc.type, id__lt=doc.id).order_by('-id').first()
    next_doc = Document.objects.filter(type=doc.type, id__gt=doc.id).order_by('id').first()

    linked_documents_raw = doc.get_linked_documents()
    all_linked_payments = doc.payments_list
    total_paid_all = doc.amount_paid

    # Pre-resolve source/target objects safely so the template never triggers
    # GenericForeignKey.__get__ directly (which crashes with ValidationError when
    # a DocumentLink stores a Document integer id but the ContentType is TrackerOrder with UUID pk).
    # Falls back to looking up Document / EDMSDocument directly when GFK fails.
    from edms.models import EDMSDocument as _EDMS
    doc_id_str = str(doc.id)
    resolved_links = []

    def _safe_resolve(link, side):
        """Resolve one side of a DocumentLink safely, falling back on GFK failures."""
        ct = link.source_type if side == 'source' else link.target_type
        oid = link.source_id if side == 'source' else link.target_id
        # 1. Try the normal GenericForeignKey path
        try:
            obj = link.source_object if side == 'source' else link.target_object
            if obj is not None:
                return obj
        except Exception:
            pass
        # 2. Fallback: check by model name so we handle ContentType mismatches
        model_name = ct.model.lower() if ct else ''
        try:
            if model_name == 'document':
                return Document.objects.get(pk=int(oid))
            elif model_name in ('edmsdocument',):
                return _EDMS.objects.get(pk=oid)
        except Exception:
            pass
        # 3. Last resort: try Document by int id regardless of ContentType
        try:
            return Document.objects.get(pk=int(oid))
        except Exception:
            pass
        return None

    for link in linked_documents_raw:
        source_obj = _safe_resolve(link, 'source')
        target_obj = _safe_resolve(link, 'target')

        # Auto-heal ContentType in DB if it was saved with EDMS ContentType for a commercial Document
        try:
            from django.contrib.contenttypes.models import ContentType
            doc_ct = ContentType.objects.get_for_model(Document)
            edms_ct = ContentType.objects.filter(app_label='edms', model='edmsdocument').first()
            if edms_ct:
                save_needed = False
                if link.source_type_id == edms_ct.id and isinstance(source_obj, Document):
                    link.source_type = doc_ct
                    save_needed = True
                if link.target_type_id == edms_ct.id and isinstance(target_obj, Document):
                    link.target_type = doc_ct
                    save_needed = True
                if save_needed:
                    link.save(update_fields=['source_type', 'target_type'])
        except Exception:
            pass

        # The "other" side is whichever side is NOT the current document
        if str(link.source_id) == doc_id_str:
            other_obj = target_obj
        elif str(link.target_id) == doc_id_str:
            other_obj = source_obj
        else:
            other_obj = target_obj or source_obj

        resolved_links.append({
            'link': link,
            'other_obj': other_obj,
            'source_obj': source_obj,
            'target_obj': target_obj,
        })

    # ── Full Document Trail Resolution (Full Chain: Quotation -> PI -> PO -> DC -> Invoice) ──
    from django.contrib.contenttypes.models import ContentType
    from core.models import DocumentLink
    from edms.models import EDMSDocument as _EDMS

    doc_ct = ContentType.objects.get_for_model(Document)
    edms_ct = ContentType.objects.filter(app_label='edms', model='edmsdocument').first()

    visited_doc_ids = {doc.id}
    queue = [doc.id]
    direct_link_map = {}
    external_links = []

    while queue:
        curr_id = queue.pop(0)
        curr_id_str = str(curr_id)

        # 1. DocumentLink records involving curr_id
        q_links = (
            Q(source_type=doc_ct, source_id=curr_id_str) |
            Q(target_type=doc_ct, target_id=curr_id_str)
        )
        if edms_ct:
            q_links |= (Q(source_type=edms_ct, source_id=curr_id_str) | Q(target_type=edms_ct, target_id=curr_id_str))

        links = DocumentLink.objects.filter(q_links).exclude(link_type='excluded')
        for lk in links:
            s_obj = _safe_resolve(lk, 'source')
            t_obj = _safe_resolve(lk, 'target')

            for obj, other in [(s_obj, t_obj), (t_obj, s_obj)]:
                if isinstance(obj, Document) and obj.id == curr_id:
                    if isinstance(other, Document):
                        direct_link_map[(min(obj.id, other.id), max(obj.id, other.id))] = lk.id
                        if other.id not in visited_doc_ids:
                            visited_doc_ids.add(other.id)
                            queue.append(other.id)
                    elif other is not None:
                        if not any(el['link'].id == lk.id for el in external_links):
                            external_links.append({
                                'link': lk,
                                'obj': other,
                                'is_edms': isinstance(other, _EDMS),
                            })

        # 2. source_document & converted_documents relationships
        related = Document.objects.filter(
            Q(id=curr_id, source_document__isnull=False) | Q(source_document_id=curr_id)
        ).values_list('id', 'source_document_id')

        for did, sid in related:
            if did and did not in visited_doc_ids:
                visited_doc_ids.add(did)
                queue.append(did)
            if sid and sid not in visited_doc_ids:
                visited_doc_ids.add(sid)
                queue.append(sid)

        # 3. PO reference number matching
        curr_doc_obj = Document.objects.filter(id=curr_id).only('po_reference_number', 'number').first()
        if curr_doc_obj:
            if curr_doc_obj.po_reference_number:
                po_matched = Document.objects.filter(number=curr_doc_obj.po_reference_number.strip()).values_list('id', flat=True)
                for pmid in po_matched:
                    if pmid not in visited_doc_ids:
                        visited_doc_ids.add(pmid)
                        queue.append(pmid)
            if curr_doc_obj.number:
                matching_ref_docs = Document.objects.filter(po_reference_number=curr_doc_obj.number.strip()).values_list('id', flat=True)
                for mrd in matching_ref_docs:
                    if mrd not in visited_doc_ids:
                        visited_doc_ids.add(mrd)
                        queue.append(mrd)

    trail_documents = list(
        Document.objects.filter(id__in=visited_doc_ids).select_related('contact')
    )

    type_priority = {'QTN': 1, 'PRO': 2, 'PO': 3, 'CHL': 4, 'INV': 5, 'CRN': 6, 'DBN': 7}
    trail_documents.sort(key=lambda d: (type_priority.get(d.type, 99), d.date or timezone.now().date(), d.id))

    for td in trail_documents:
        td.is_current = (td.id == doc.id)
        pair_key = (min(doc.id, td.id), max(doc.id, td.id))
        td.direct_link_id = direct_link_map.get(pair_key)

    from .services import TrackingService
    tracking_url = TrackingService.get_tracking_url(doc.courier_partner, doc.transport_doc_no, getattr(doc, 'custom_tracking_url', None))

    import re
    from config.models import CompanyProfile
    company = CompanyProfile.objects.first()

    eway_from_pincode = '753011'
    ship_addr = getattr(doc, 'ship_from_address', '') or getattr(doc, 'bill_from_address', '') or (company.header_address if company else '')
    if ship_addr:
        pin_m = re.search(r'\b[1-9][0-9]{5}\b', ship_addr)
        if pin_m:
            eway_from_pincode = pin_m.group(0)

    eway_to_pincode = '754001'
    dest_addr = getattr(doc, 'shipping_address', '') or getattr(doc, 'billing_address', '') or (doc.contact.address if doc.contact else '')
    if dest_addr:
        pin_m = re.search(r'\b[1-9][0-9]{5}\b', dest_addr)
        if pin_m:
            eway_to_pincode = pin_m.group(0)

    installation_cert = None
    try:
        installation_cert = doc.installation_certificate
    except Exception:
        pass

    training_cert = None
    try:
        training_cert = doc.training_certificate
    except Exception:
        pass

    return render(request, 'documents/document_preview.html', {
        'doc': doc,
        'preview_html': preview_html,
        'total_paid': total_paid,
        'balance_due': balance_due,
        'paid_percentage': paid_percentage,
        'document_types': Document.DOCUMENT_TYPES,
        'prev_doc': prev_doc,
        'next_doc': next_doc,
        'linked_documents': linked_documents_raw,
        'resolved_links': resolved_links,
        'trail_documents': trail_documents,
        'external_links': external_links,
        'all_linked_payments': all_linked_payments,
        'total_paid_all': total_paid_all,
        'tracking_url': tracking_url,
        'courier_carriers': TrackingService.CARRIERS,
        'eway_from_pincode': eway_from_pincode,
        'eway_to_pincode': eway_to_pincode,
        'installation_cert': installation_cert,
        'training_cert': training_cert,
    })



# ─── HTML Preview (raw doc HTML inside iframe) ────────────────────────────────
@require_permission('DOCUMENTS', 'read')
def document_html_preview(request, document_id):
    doc = get_object_or_404(Document, id=document_id)
    return HttpResponse(PDFService.render_html(doc, request=request))


# ─── Document Preview Data (JSON for sidebar preview card) ────────────────────
@require_permission('DOCUMENTS', 'read')
def document_preview_data(request, document_id):
    doc = get_object_or_404(Document, id=document_id)
    items = []
    for item in doc.items.select_related('product').all().order_by('id'):
        has_product = item.product is not None
        items.append({
            'name': item.product.name if has_product else (item.name or ''),
            'sku': item.product.sku if has_product else (getattr(item, 'part_number', '') or ''),
            'qty': float(item.quantity),
            'unit': item.unit or (item.product.unit if has_product else 'EA') or 'EA',
            'unit_price': float(item.unit_price),
            'tax_rate': float(item.tax_rate),
            'total': float(item.total),
        })
    data = {
        'id': doc.id,
        'number': doc.number,
        'type': doc.get_type_display(),
        'status': doc.status,
        'date': doc.date.strftime('%d %b %Y'),
        'customer': doc.contact.name,
        'subtotal': float(doc.subtotal),
        'tax_total': float(doc.tax_total),
        'grand_total': float(doc.grand_total),
        'amount_paid': float(doc.amount_paid),
        'balance_due': float(doc.balance_due),
        'payment_percentage': float(doc.payment_percentage),
        'items': items,
        'preview_url': f'/documents/{doc.id}/preview/',
        'pdf_url': f'/documents/{doc.id}/pdf/',
    }
    return JsonResponse(data)



# ─── PDF Generation ───────────────────────────────────────────────────────────
def generate_pdf(request, document_id):
    """
    Generate and serve document PDF.
    Accessible with authenticated user permission OR via cryptographically signed token.
    """
    token = request.GET.get('token')
    if token:
        from django.core.signing import Signer, BadSignature
        signer = Signer(salt="document-public-view-salt")
        try:
            signed_id = signer.unsign(token)
            if str(signed_id) != str(document_id):
                return HttpResponse("Invalid access token.", status=403)
        except BadSignature:
            return HttpResponse("Invalid or expired document link.", status=403)
    else:
        # Require user authentication and permission
        if not request.user.is_authenticated or not request.user.has_section_perm('DOCUMENTS', 'read'):
            from django.contrib.auth.views import redirect_to_login
            return redirect_to_login(request.get_full_path())

    doc = get_object_or_404(Document, id=document_id)
    try:
        pdf_file = PDFService.render_pdf(doc, request=request)
        response = HttpResponse(pdf_file, content_type='application/pdf')
        
        # Format filename: QTN_2026_27_06_0243_KIIT.pdf
        safe_number = doc.number.replace('-', '_').replace('/', '_')
        safe_contact = str(doc.contact.name).replace(' ', '_')
        filename = f"{safe_number}_{safe_contact}.pdf"
        
        if request.GET.get('download') == '1':
            response['Content-Disposition'] = f'attachment; filename="{filename}"'
        else:
            response['Content-Disposition'] = f'inline; filename="{filename}"'
            
        return response
    except Exception as e:
        warning_msg = (
            "<div style='background:#fee2e2;color:#991b1b;padding:15px;text-align:center;"
            "font-family:sans-serif;border-bottom:2px solid #ef4444;margin-bottom:20px;'>"
            "<strong>PDF library unavailable:</strong> Showing HTML preview instead. "
            f"<br><small>{e}</small></div>"
        )
        return HttpResponse(warning_msg + PDFService.render_html(doc, request=request))


# ─── PDF Print (Open PDF in popup → auto-trigger browser print dialog) ─────────
@require_permission('DOCUMENTS', 'read')
def print_pdf(request, document_id):
    """
    Serve a minimal HTML page that opens the real PDF URL in a popup/new tab
    and auto-triggers the browser's native print dialog.
    Because we open the actual PDF URL (not base64), the print output is
    identical to a manually downloaded PDF.
    """
    doc = get_object_or_404(Document, id=document_id)
    # Build the absolute PDF URL so JavaScript can open it
    pdf_url = request.build_absolute_uri(f'/documents/{document_id}/pdf/')
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>Print \u2013 {doc.number}</title>
    <style>
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        html, body {{
            width: 100%;
            height: 100%;
            background: white;
            display: flex;
            align-items: center;
            justify-content: center;
            font-family: "Segoe UI", Roboto, Arial, sans-serif;
            color: #333;
        }}
        .card {{
            text-align: center;
            padding: 40px 50px;
            border-radius: 16px;
            border: 1px solid #e5e7eb;
            box-shadow: 0 4px 24px rgba(0,0,0,0.08);
            background: white;
        }}
        .spinner {{
            width: 44px; height: 44px;
            border: 4px solid #f3f3f3;
            border-top: 4px solid #e31837;
            border-radius: 50%;
            animation: spin 0.8s linear infinite;
            margin: 0 auto 18px auto;
        }}
        @keyframes spin {{ to {{ transform: rotate(360deg); }} }}
        h2 {{ font-size: 18px; font-weight: 600; margin-bottom: 6px; color: #111; }}
        p {{ font-size: 13px; color: #666; }}
        @media print {{ body {{ display: none; }} }}
    </style>
</head>
<body>
    <div class="card">
        <div class="spinner"></div>
        <h2>Generating Print Preview</h2>
        <p>Opening the PDF print dialog for <strong>{doc.number}</strong>&hellip;</p>
    </div>
    <script>
        // Open the real PDF URL in a new window — browser renders it natively
        // then trigger print() on that window.
        var pdfWin = window.open('{pdf_url}', '_blank');

        // Poll until the PDF window is ready (loaded), then trigger print.
        // Most modern browsers open PDFs in their own viewer; we call print()
        // on it which opens the native print dialog with perfect PDF quality.
        var attempts = 0;
        var checker = setInterval(function () {{
            attempts++;
            try {{
                if (pdfWin && !pdfWin.closed) {{
                    pdfWin.focus();
                    pdfWin.print();
                    clearInterval(checker);
                    // Close this intermediary tab after a short delay
                    setTimeout(function () {{ window.close(); }}, 1500);
                }}
            }} catch (e) {{
                // Cross-origin / PDF-viewer restriction — just let user print manually
                clearInterval(checker);
                document.querySelector('h2').textContent = 'PDF Opened';
                document.querySelector('p').textContent =
                    'Use Ctrl+P (or Cmd+P on Mac) in the PDF tab to print.';
                document.querySelector('.spinner').style.display = 'none';
                setTimeout(function () {{ window.close(); }}, 3000);
            }}
            if (attempts > 20) {{ clearInterval(checker); }}
        }}, 300);
    </script>
</body>
</html>"""
    return HttpResponse(html)


# ─── Public Customer Document View (Secure Signed Token / No Login Needed) ────
def public_document_view(request, token):
    """
    Publicly view/download a commercial document securely using a cryptographically signed token.
    Customers CANNOT change the URL number to view other documents.
    No login required for the customer.
    """
    from django.core.signing import Signer, BadSignature
    signer = Signer(salt="document-public-view-salt")
    try:
        doc_id = signer.unsign(token)
    except BadSignature:
        return HttpResponse("<h1>403 Forbidden</h1><p>Invalid or expired document link.</p>", status=403)

    doc = get_object_or_404(Document, id=doc_id)
    
    # If ?pdf=1 is requested, serve PDF directly
    if request.GET.get('pdf') == '1':
        return generate_pdf(request, doc.id)

    company = CompanyProfile.objects.first()
    # Render branded public viewer page
    return render(request, 'documents/public_document_view.html', {
        'doc': doc,
        'token': token,
        'company': company,
        'preview_html': PDFService.render_html(doc, request=request),
    })


# ─── Email Document API (Auto-Attaches PDF + Secure Link) ─────────────────────
@require_POST
@require_permission('DOCUMENTS', 'write')
def email_document_api(request, document_id):
    """
    Sends the commercial document directly to the client's email.
    Auto-attaches the rendered PDF and provides the secure token link.
    """
    import json
    from django.core.mail import EmailMultiAlternatives
    from django.conf import settings
    from config.models import CompanyProfile

    doc = get_object_or_404(Document, id=document_id)
    try:
        data = json.loads(request.body) if request.body else {}
    except Exception:
        data = {}

    recipient_email = (data.get('email') or (doc.contact.email if doc.contact else '')).strip()
    if not recipient_email:
        return JsonResponse({'success': False, 'error': 'Recipient email address is required.'}, status=400)

    company = CompanyProfile.objects.first()
    company_name = company.name if company else "ODtech Solutions"
    doc_type_name = doc.get_type_display()
    
    # Generate public secure token link
    token = doc.get_access_token()
    site_url = request.build_absolute_uri('/')[:-1]
    public_url = f"{site_url}/documents/v/{token}/"
    total_formatted = f"₹{doc.grand_total:,.2f}"

    subject = f"[{company_name}] {doc_type_name}: {doc.number}"

    # Plain text body
    text_body = f"""Dear {doc.contact.name},

Greetings from {company_name}! Please find the details of your {doc_type_name.lower()} attached:

• Document No: {doc.number}
• Total Amount: {total_formatted}

You can also view and download the official digital document online at:
{public_url}

The official PDF document has been attached to this email for your reference.
If you have any questions or require modifications, feel free to reply directly to this email.

Best Regards,
{company_name}
"""

    # Rich responsive HTML body using styled template with ODtech logo
    context = {
        'doc': doc,
        'company': company,
        'company_name': company_name,
        'doc_type_name': doc_type_name,
        'public_url': public_url,
        'total_formatted': total_formatted,
        'logo_url': 'https://odtechsolutions.com/wp-content/uploads/2025/11/fvbb.png',
    }
    html_body = render_to_string('documents/email_document.html', context, request=request)

    msg = EmailMultiAlternatives(
        subject=subject,
        body=text_body,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[recipient_email],
    )
    msg.attach_alternative(html_body, "text/html")

    # Render & Attach the PDF
    try:
        pdf_content = PDFService.render_pdf(doc, request=request)
        safe_number = doc.number.replace('-', '_').replace('/', '_')
        safe_contact = str(doc.contact.name).replace(' ', '_')
        pdf_filename = f"{safe_number}_{safe_contact}.pdf"
        msg.attach(pdf_filename, pdf_content, 'application/pdf')
    except Exception as pdf_err:
        logger.warning("email_document_api: Could not attach PDF: %s", pdf_err)

    try:
        msg.send(fail_silently=False)
        return JsonResponse({'success': True, 'message': f'Document successfully emailed to {recipient_email}.'})
    except Exception as err:
        logger.error("email_document_api: Failed to send email: %s", err, exc_info=True)
        return JsonResponse({'success': False, 'error': f'Failed to send email: {str(err)}'}, status=500)
@require_permission('DOCUMENTS', 'write')
def delete_document(request, document_id):
    company = CompanyProfile.objects.first()
    if company and not company.allow_document_deletion:
        messages.error(request, 'Document deletion is disabled in system settings.')
        return redirect('document_list')
        
    doc = get_object_or_404(Document, id=document_id)
    if request.method == 'POST':
        doc_number = doc.number
        doc.delete()
        messages.success(request, f'Document {doc_number} deleted successfully.')
        return redirect('document_list')
    # GET → confirmation
    return render(request, 'documents/document_confirm_delete.html', {'doc': doc, 'company': company})


# ─── Change Document Status (Admin / Accountant only) ─────────────────────────
@require_permission('DOCUMENTS', 'read')
def change_document_status(request, document_id):
    doc = get_object_or_404(Document, id=document_id)
    if request.method == 'POST':
        new_status = request.POST.get('status')
        if new_status not in [c[0] for c in Document.STATUS_CHOICES]:
            messages.error(request, "Invalid status choice.")
        else:
            if new_status == 'Approved':
                DocumentService.approve_document(doc.id)
                messages.success(request, f"Document {doc.number} has been approved.")
            else:
                # If reverting from Approved, or changing to Cancelled, etc.
                doc.status = new_status
                doc.save(update_fields=['status', 'updated_at'])
                messages.success(request, f"Document {doc.number} status changed to {new_status}.")
        return redirect('document_preview', document_id=doc.id)
    return redirect('document_list')


@require_permission('DOCUMENTS', 'read')
def toggle_skip_reminder(request, document_id):
    doc = get_object_or_404(Document, id=document_id)
    if request.method == 'POST':
        try:
            from reporting.models import PaymentReminder
            existing = PaymentReminder.objects.filter(document=doc, is_completed=False).first()
            if existing:
                existing.delete()
                in_reminders = False
                action = "removed from"
            else:
                doc_type_name = doc.get_type_display() if hasattr(doc, 'get_type_display') else doc.type
                party_name = doc.contact.name if doc.contact else "Customer"
                PaymentReminder.objects.create(
                    created_by=request.user if request.user.is_authenticated else None,
                    document=doc,
                    title=f"{doc_type_name} #{doc.number or doc.id}",
                    party=party_name,
                    amount=doc.balance_due_inr,
                    due_date=doc.date,
                    reminder_type='receivable' if doc.type in ['INV', 'PRO'] else 'payable',
                    is_urgent=True,
                )
                in_reminders = True
                action = "added to"
            
            doc.skip_reminder = not in_reminders
            doc.save(update_fields=['skip_reminder', 'updated_at'])
        except Exception:
            doc.skip_reminder = not doc.skip_reminder
            doc.save(update_fields=['skip_reminder', 'updated_at'])
            in_reminders = not doc.skip_reminder
            action = "restored to" if in_reminders else "skipped from"

        msg = f"Document {doc.number or doc.id} {action} payment reminders."
        messages.success(request, msg)
        if request.headers.get('x-requested-with') == 'XMLHttpRequest' or request.GET.get('format') == 'json':
            return JsonResponse({
                'success': True,
                'in_reminders': in_reminders,
                'skip_reminder': doc.skip_reminder,
                'message': msg
            })
        next_url = request.POST.get('next') or request.META.get('HTTP_REFERER') or f"/documents/{doc.id}/preview/"
        return redirect(next_url)
    return redirect('document_preview', document_id=doc.id)


@require_permission('DOCUMENTS', 'read')
def get_next_number_api(request):
    """Returns the next available n+1 document number for a given document type."""
    doc_type = request.GET.get('type', 'QTN')
    doc_id = request.GET.get('doc_id')
    doc_id = int(doc_id) if doc_id and doc_id.isdigit() else None
    doc_date = request.GET.get('date') or None
    next_num = NumberingService.generate_document_number(doc_type, document_date=doc_date, exclude_doc_id=doc_id)
    return JsonResponse({'success': True, 'type': doc_type, 'next_number': next_num})


@require_permission('DOCUMENTS', 'read')
def get_po_items_api(request, document_id):
    """Returns PO items for stock receiving modal with already received & remaining quantities."""
    doc = get_object_or_404(Document, id=document_id)
    from inventory.models import StockTransaction
    from django.db.models import Sum

    items_data = []
    for item in doc.items.select_related('product'):
        ordered_qty = Decimal(str(item.quantity))
        
        # Calculate already received quantity for this product on this PO
        already_received = Decimal('0')
        if item.product_id:
            already_received = StockTransaction.objects.filter(
                reference_document=doc.number,
                product_id=item.product_id,
                transaction_type='IN'
            ).aggregate(total=Sum('quantity'))['total'] or Decimal('0')
            
        remaining_qty = max(Decimal('0'), ordered_qty - already_received)

        items_data.append({
            'item_id': item.id,
            'product_id': item.product_id,
            'name': item.name or (item.product.name if item.product else 'Unnamed Item'),
            'sku': item.product.sku if item.product else (item.part_number or ''),
            'unit': item.unit or (item.product.unit if item.product else 'Nos'),
            'ordered_qty': float(ordered_qty),
            'already_received_qty': float(already_received),
            'remaining_qty': float(remaining_qty),
            'current_stock': float(item.product.current_stock) if item.product else 0,
        })
    return JsonResponse({
        'success': True,
        'doc_number': doc.number,
        'doc_type': doc.type,
        'items': items_data
    })


@require_permission('DOCUMENTS', 'write')
def receive_po_items_api(request, document_id):
    """Receives selected items from a PO and increases inventory stock."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid HTTP method'})
    
    doc = get_object_or_404(Document, id=document_id)
    try:
        data = json.loads(request.body)
        received_items = data.get('received_items', [])
        remarks = (data.get('remarks') or '').strip() or f"Goods received for PO #{doc.number}"
        
        if not received_items:
            return JsonResponse({'success': False, 'error': 'Please select at least one item to receive.'})
            
        from inventory.services import StockService
        total_received = 0
        
        for r_item in received_items:
            product_id = r_item.get('product_id')
            try:
                received_qty = Decimal(str(r_item.get('received_qty', 0)))
            except Exception:
                received_qty = Decimal('0')
                
            if product_id and received_qty > 0:
                StockService.create_transaction(
                    product_id=product_id,
                    transaction_type='IN',
                    quantity=received_qty,
                    reference_document=doc.number,
                    remarks=remarks
                )
                total_received += 1
                
        if doc.status != 'Approved':
            doc.status = 'Approved'
            doc.save(update_fields=['status', 'updated_at'])
            
        return JsonResponse({
            'success': True,
            'message': f"Successfully received {total_received} item(s) and updated inventory stock!"
        })
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})

# ─── Product Search API ───────────────────────────────────────────────────────
@require_permission('DOCUMENTS', 'read')
def search_products(request):
    query = request.GET.get('q', '')
    if len(query) < 2:
        return JsonResponse([], safe=False)
    from django.db.models import Q
    products = Product.objects.filter(
        Q(name__icontains=query) | Q(sku__icontains=query)
    ).order_by('name')[:15]
    data = [
        {
            'id': p.id,
            'name': p.name,
            'sku': getattr(p, 'sku', ''),
            'unit': getattr(p, 'unit', 'EA'),
            'price': str(p.selling_price) if hasattr(p, 'selling_price') else '0.00',
            'tax_rate': str(p.tax_rate),
            'hsn_code': p.hsn_code or '',
            'description': p.description or '',
            'warranty_months': getattr(p, 'warranty_months', 12) or 12,
        }
        for p in products
    ]
    return JsonResponse(data, safe=False)


# ─── Create / Edit Document ─────────────────────────────────────────────────────
def document_form(request, doc=None, default_type='QTN'):
    if default_type == 'PI':
        default_type = 'PRO'
    elif default_type == 'DC':
        default_type = 'CHL'

    if request.method == 'POST':
        action = request.POST.get('action', 'save_as_new') # 'update' or 'save_as_new'
        contact_id = request.POST.get('contact')
        doc_type = request.POST.get('type', default_type)
        if doc_type == 'PI':
            doc_type = 'PRO'
        elif doc_type == 'DC':
            doc_type = 'CHL'
        currency = request.POST.get('currency', 'INR').strip()
        exchange_rate = request.POST.get('exchange_rate', '').strip()
        terms_and_conditions = request.POST.get('terms_and_conditions')
        show_gst = request.POST.get('show_gst') in ('on', 'true', True)
        split_gst = request.POST.get('split_gst') in ('on', 'true', True)
        force_igst = request.POST.get('force_igst') in ('on', 'true', True)
        show_payment_summary = request.POST.get('show_payment_summary') in ('on', 'true', True)
        discount_type = request.POST.get('discount_type', 'none')
        discount_value = request.POST.get('discount_value', '0.00')
        payment_milestones = request.POST.get('payment_milestones')
        numbering_mode = request.POST.get('numbering_mode', 'auto')
        manual_number = request.POST.get('number', '').strip()
        po_reference_number = request.POST.get('po_reference_number', '').strip()
        po_date = request.POST.get('po_date', '').strip() or None
        invoice_date = request.POST.get('invoice_date', '').strip() or None
        place_of_supply = normalize_place_of_supply(request.POST.get('place_of_supply', '21-Odisha'))
        quotation_asked_by = request.POST.get('quotation_asked_by', '').strip() or None
        enable_warranty = request.POST.get('enable_warranty') in ('on', 'true', True)
        original_invoice_number = request.POST.get('original_invoice_number', '').strip() or None
        original_invoice_date = request.POST.get('original_invoice_date', '').strip() or None
        note_reason = request.POST.get('note_reason', '').strip() or None
        if doc_type not in ['CRN', 'DBN']:
            original_invoice_number = None
            original_invoice_date = None
            note_reason = None
        source_document_id = request.POST.get('source_document_id', '').strip() or None
        applied_notes_json = request.POST.get('applied_notes_json', '[]')
        try:
            applied_credit_notes = json.loads(applied_notes_json) if applied_notes_json else []
        except Exception:
            applied_credit_notes = []
        shipping_address = request.POST.get('shipping_address', '').strip()
        shipping_name = request.POST.get('shipping_name', '').strip()
        bill_from_name = request.POST.get('bill_from_name', '').strip()
        bill_from_address = request.POST.get('bill_from_address', '').strip()
        bill_from_gstin = request.POST.get('bill_from_gstin', '').strip()
        ship_from_name = request.POST.get('ship_from_name', '').strip()
        ship_from_address = request.POST.get('ship_from_address', '').strip()
        ship_from_gstin = request.POST.get('ship_from_gstin', '').strip()
        billing_name = request.POST.get('billing_name', '').strip()
        billing_address = request.POST.get('billing_address', '').strip()
        billing_gstin = request.POST.get('billing_gstin', '').strip()
        repeat_header = request.POST.get('repeat_header') in ('on', 'true', True)
        
        # Transporter Details POST parameters (For Delivery Challans)
        transporter_details = request.POST.get('transporter_details', 'Local Transportation').strip()
        vehicle_number = request.POST.get('vehicle_number', '').strip()
        transport_doc_no = request.POST.get('transport_doc_no', '').strip()
        transport_doc_date = request.POST.get('transport_doc_date', '').strip() or None
        eway_bill = request.POST.get('eway_bill', '').strip()
        eway_bill_date = request.POST.get('eway_bill_date', '').strip() or None
        transport_reason = request.POST.get('transport_reason', 'Refilling only, No Commercial involvement.').strip()
        
        items_json = request.POST.get('items_json', '[]')
        table_columns_json = request.POST.get('table_columns', '{}')
        
        try:
            table_columns = json.loads(table_columns_json)
        except json.JSONDecodeError:
            table_columns = {}

        try:
            items = json.loads(items_json)
        except json.JSONDecodeError:
            items = []

        # Validate contact and items
        contact = None
        if contact_id:
            try:
                contact = Contact.objects.get(id=contact_id)
            except (Contact.DoesNotExist, ValueError):
                pass

        valid_items = [item for item in items if item.get("product_id") or item.get("name")]

        errors = []
        if not contact:
            errors.append("Please select a valid customer.")
        if not valid_items:
            errors.append("Please add at least one line item.")

        if numbering_mode == 'manual':
            if not manual_number:
                errors.append("Please enter a document number.")
            else:
                # Check uniqueness
                duplicate_qs = Document.objects.filter(number=manual_number)
                if action == 'update' and doc:
                    duplicate_qs = duplicate_qs.exclude(id=doc.id)
                if duplicate_qs.exists():
                    errors.append(f"Document number '{manual_number}' already exists. Please choose a unique number.")

        if errors:
            for error in errors:
                messages.error(request, error)

            class DummyContact:
                def __init__(self, id):
                    self.id = id

            class DummyDoc:
                def __init__(self):
                    import datetime
                    
                    def parse_date(d_str):
                        if not d_str:
                            return None
                        try:
                            return datetime.datetime.strptime(d_str, '%Y-%m-%d').date()
                        except ValueError:
                            return None
                            
                    self.type = doc_type
                    self.numbering_mode = numbering_mode
                    self.number = manual_number if numbering_mode == 'manual' else (doc.number if doc else 'DRAFT')
                    self.contact = contact if contact else DummyContact('')
                    self.discount_type = discount_type
                    self.discount_value = discount_value
                    self.split_gst = split_gst
                    self.show_gst = show_gst
                    self.terms_and_conditions = terms_and_conditions
                    self.payment_milestones = payment_milestones
                    self.table_columns = table_columns
                    self.po_reference_number = po_reference_number
                    self.po_date = parse_date(po_date)
                    self.date = parse_date(invoice_date)
                    self.place_of_supply = place_of_supply
                    self.enable_warranty = enable_warranty
                    self.shipping_address = shipping_address
                    self.shipping_name = shipping_name
                    self.repeat_header = repeat_header
                    self.transporter_details = transporter_details
                    self.vehicle_number = vehicle_number
                    self.transport_doc_no = transport_doc_no
                    self.transport_doc_date = parse_date(transport_doc_date)
                    self.eway_bill = eway_bill
                    self.eway_bill_date = parse_date(eway_bill_date)
                    self.transport_reason = transport_reason
                    self.original_invoice_number = original_invoice_number
                    self.original_invoice_date = parse_date(original_invoice_date)
                    self.note_reason = note_reason
                    self.source_document = None
                def get_type_display(self):
                    return dict(Document.DOCUMENT_TYPES).get(self.type, self.type)
                def __bool__(self):
                    return bool(action == 'update' and doc is not None)

            contacts = Contact.objects.filter(contact_type__in=['Customer', 'Both'])
            recent_docs = Document.objects.all().order_by('-id')[:5]
            company = CompanyProfile.objects.first()

            return render(request, 'documents/document_create.html', {
                'contacts': contacts,
                'recent_docs': recent_docs,
                'doc': DummyDoc(),
                'default_type': default_type,
                'existing_items_json': items_json,
                'existing_applied_notes_json': applied_notes_json,
                'table_columns_json': table_columns_json,
                'milestones_json': payment_milestones or "[]",
                'document_types': Document.DOCUMENT_TYPES,
                'company': company,
                'next_number': manual_number if numbering_mode == 'manual' else (doc.number if doc else NumberingService.generate_document_number(default_type)),
            })

        if action == 'update' and doc:
            source_doc = None
            if source_document_id:
                source_doc = Document.objects.filter(id=source_document_id).first()
            target_doc = DocumentService.update_document(
                doc,
                doc_type,
                contact_id,
                items,
                currency=currency,
                exchange_rate=exchange_rate,
                terms_and_conditions=terms_and_conditions,
                show_gst=show_gst,
                split_gst=split_gst,
                discount_type=discount_type,
                discount_value=discount_value,
                payment_milestones=payment_milestones,
                numbering_mode=numbering_mode,
                number=manual_number if numbering_mode == 'manual' else None,
                table_columns=table_columns,
                po_reference_number=po_reference_number,
                po_date=po_date,
                invoice_date=invoice_date,
                original_invoice_number=original_invoice_number,
                original_invoice_date=original_invoice_date,
                note_reason=note_reason,
                source_document=source_doc or doc.source_document,
                applied_credit_notes=applied_credit_notes,
                place_of_supply=place_of_supply,
                quotation_asked_by=quotation_asked_by,
                enable_warranty=enable_warranty,
                shipping_address=shipping_address,
                shipping_name=shipping_name,
                bill_from_name=bill_from_name,
                bill_from_address=bill_from_address,
                bill_from_gstin=bill_from_gstin,
                ship_from_name=ship_from_name,
                ship_from_address=ship_from_address,
                ship_from_gstin=ship_from_gstin,
                billing_name=billing_name,
                billing_address=billing_address,
                billing_gstin=billing_gstin,
                repeat_header=repeat_header,
                force_igst=force_igst,
                show_payment_summary=show_payment_summary,
                transporter_details=transporter_details,
                vehicle_number=vehicle_number,
                transport_doc_no=transport_doc_no,
                transport_doc_date=transport_doc_date,
                eway_bill=eway_bill,
                eway_bill_date=eway_bill_date,
                transport_reason=transport_reason,
                created_by=request.user,
            )
        else:
            source_doc = None
            if source_document_id:
                source_doc = Document.objects.filter(id=source_document_id).first()
            if not source_doc:
                convert_from_id = request.GET.get('convert_from')
                if convert_from_id:
                    source_doc = Document.objects.filter(id=convert_from_id).first()
            if not source_doc:
                src_param = request.GET.get('source_id') or request.GET.get('source_doc')
                if src_param:
                    source_doc = Document.objects.filter(id=src_param).first()

            if doc_type in ['CRN', 'DBN']:
                if source_doc and not original_invoice_number and source_doc.type == 'INV':
                    original_invoice_number = source_doc.number
                if source_doc and not original_invoice_date and source_doc.type == 'INV':
                    original_invoice_date = source_doc.date

            source_order_id = request.POST.get('source_order_id') or request.GET.get('source_order')
            source_order = None
            if source_order_id:
                try:
                    from tracker.models import Order
                    source_order = Order.objects.filter(id=source_order_id).first()
                except Exception:
                    pass
                
            target_doc = DocumentService.create_document(
                doc_type,
                contact_id,
                items,
                currency=currency,
                exchange_rate=exchange_rate,
                terms_and_conditions=terms_and_conditions,
                show_gst=show_gst,
                split_gst=split_gst,
                discount_type=discount_type,
                discount_value=discount_value,
                payment_milestones=payment_milestones,
                numbering_mode=numbering_mode,
                number=manual_number if numbering_mode == 'manual' else None,
                table_columns=table_columns,
                po_reference_number=po_reference_number,
                po_date=po_date,
                invoice_date=invoice_date,
                original_invoice_number=original_invoice_number,
                original_invoice_date=original_invoice_date,
                note_reason=note_reason,
                source_document=source_doc,
                applied_credit_notes=applied_credit_notes,
                source_order=source_order,
                place_of_supply=place_of_supply,
                quotation_asked_by=quotation_asked_by,
                enable_warranty=enable_warranty,
                shipping_address=shipping_address,
                shipping_name=shipping_name,
                bill_from_name=bill_from_name,
                bill_from_address=bill_from_address,
                bill_from_gstin=bill_from_gstin,
                ship_from_name=ship_from_name,
                ship_from_address=ship_from_address,
                ship_from_gstin=ship_from_gstin,
                billing_name=billing_name,
                billing_address=billing_address,
                billing_gstin=billing_gstin,
                repeat_header=repeat_header,
                force_igst=force_igst,
                show_payment_summary=show_payment_summary,
                transporter_details=transporter_details,
                vehicle_number=vehicle_number,
                transport_doc_no=transport_doc_no,
                transport_doc_date=transport_doc_date,
                eway_bill=eway_bill,
                eway_bill_date=eway_bill_date,
                transport_reason=transport_reason,
                created_by=request.user,
            )

        # Optional payment tracking
        payment_amount = request.POST.get('payment_amount', '').strip()
        if payment_amount:
            try:
                amt = float(payment_amount)
                if amt > 0:
                    from payments.models import Payment
                    Payment.objects.create(
                        contact_id=contact_id,
                        document_ref=target_doc.number,
                        amount=amt,
                        payment_mode=request.POST.get('payment_mode', 'Cash'),
                        reference_number=request.POST.get('payment_reference', '').strip() or None,
                        notes=request.POST.get('payment_notes', '').strip() or None,
                    )
            except ValueError:
                pass

        # Redirect to preview page
        return redirect('document_preview', document_id=target_doc.id)

    is_conversion = False
    convert_from = request.GET.get('convert_from')
    target_type = request.GET.get('target_type', default_type)

    if convert_from and not request.method == 'POST':
        try:
            doc = Document.objects.get(id=convert_from)
            is_conversion = True
            default_type = target_type
        except Document.DoesNotExist:
            pass

    contacts = Contact.objects.filter(contact_type__in=['Customer', 'Both'])
    recent_docs = Document.objects.all().order_by('-id')[:5]
    source_document = None
    
    # Pre-populate items if editing or converting
    existing_items = []
    source_order = None
    matched_contact = None
    if doc:
        for di in doc.items.all().order_by('id'):
            gross = float(di.quantity) * float(di.unit_price)
            pct = round((float(di.discount) / gross * 100), 2) if gross > 0 else 0
            existing_items.append({
                'product_id': '' if (di.product and getattr(di.product, 'sku', '') == 'CUSTOM') else (di.product_id or ''),
                'name': di.name or (di.product.name if di.product else 'Custom Line Item'),
                'description': di.description or '',
                'part_number': di.part_number or '',
                'qty': float(di.quantity),
                'unit': di.unit or (di.product.unit if di.product else 'EA'),
                'rate': float(di.unit_price),
                'discount': float(di.discount),
                'discount_pct': pct,
                'tax': float(di.tax_rate),
                'total': float(di.total),
                'hsn_code': di.hsn_code or (di.product.hsn_code if di.product else ''),
                'serial_number': di.serial_number or '',
                'has_warranty': di.has_warranty,
                'model': di.model or '',
                'warranty_period': di.warranty_period or '',
                'warranty_start_date': di.warranty_start_date.strftime('%Y-%m-%d') if di.warranty_start_date else '',
            })
    else:
        source_doc_param = request.GET.get('source_id') or request.GET.get('source_doc')
        if source_doc_param and not request.method == 'POST':
            try:
                source_document = Document.objects.filter(id=source_doc_param).first()
                if source_document:
                    matched_contact = source_document.contact
                    if default_type in ['CRN', 'DBN']:
                        for di in source_document.items.all().order_by('id'):
                            gross = float(di.quantity) * float(di.unit_price)
                            pct = round((float(di.discount) / gross * 100), 2) if gross > 0 else 0
                            existing_items.append({
                                'product_id': '' if (di.product and getattr(di.product, 'sku', '') == 'CUSTOM') else (di.product_id or ''),
                                'name': di.name or (di.product.name if di.product else 'Line Item'),
                                'description': di.description or '',
                                'part_number': di.part_number or '',
                                'qty': float(di.quantity),
                                'unit': di.unit or (di.product.unit if di.product else 'EA'),
                                'rate': float(di.unit_price),
                                'discount': float(di.discount),
                                'discount_pct': pct,
                                'tax': float(di.tax_rate),
                                'total': float(di.total),
                                'hsn_code': di.hsn_code or (di.product.hsn_code if di.product else ''),
                                'serial_number': di.serial_number or '',
                                'has_warranty': di.has_warranty,
                                'model': di.model or '',
                                'warranty_period': di.warranty_period or '',
                                'warranty_start_date': di.warranty_start_date.strftime('%Y-%m-%d') if di.warranty_start_date else '',
                            })
            except Exception:
                pass

        source_order_id = request.GET.get('source_order')
        seeded = request.session.pop('seeded_quotation_items', None)
        if seeded:
            existing_items = seeded
        elif source_order_id and not request.method == 'POST':
            try:
                from tracker.models import Order
                source_order = Order.objects.prefetch_related('products').get(id=source_order_id)
                if source_order.customer_name or source_order.customer_phone:
                    matched_contact = Contact.objects.filter(
                        Q(name__iexact=source_order.customer_name) |
                        Q(phone__iexact=source_order.customer_phone) |
                        Q(name__icontains=source_order.customer_name)
                    ).first()
                selected_prod_ids = request.GET.get('product_ids', '').strip()
                selected_set = set(selected_prod_ids.split(',')) if selected_prod_ids else None
                
                # Check for custom dispatch quantities encoded in query (e.g. qty_PROD_ID=5)
                for prod in source_order.products.all():
                    if selected_set and str(prod.id) not in selected_set:
                        continue
                    
                    custom_qty_val = request.GET.get(f'qty_{prod.id}')
                    if custom_qty_val:
                        try:
                            qty = float(custom_qty_val)
                        except Exception:
                            qty = float(prod.quantity) if prod.quantity else 1.0
                    else:
                        qty = float(prod.quantity) if prod.quantity else 1.0

                    rate = float(prod.selling_price_ex_gst) if prod.selling_price_ex_gst else 0.0
                    tax = float(prod.gst_percentage) if prod.gst_percentage else 18.0

                    desc_parts = []
                    mm = (prod.make_or_model or '').strip()
                    pdesc = (prod.description or '').strip()
                    if mm and mm != '-':
                        desc_parts.append(mm)
                    if pdesc and pdesc != '-':
                        if not desc_parts or desc_parts[0].lower() not in pdesc.lower():
                            desc_parts.append(pdesc)
                    combined_desc = '\n'.join(desc_parts)
                    
                    existing_items.append({
                        'product_id': '',
                        'name': prod.item_name,
                        'description': combined_desc,
                        'part_number': '',
                        'qty': qty,
                        'unit': prod.uom or 'Pcs',
                        'rate': rate,
                        'discount': 0.0,
                        'discount_pct': 0.0,
                        'tax': tax,
                        'total': qty * rate,
                        'hsn_code': '',
                        'serial_number': '',
                        'has_warranty': False,
                        'model': prod.make_or_model or '',
                        'warranty_period': '',
                        'warranty_start_date': '',
                    })
            except Exception:
                pass

        if not existing_items:
            existing_items = [{
                'product_id': '',
                'name': '',
                'description': '',
                'part_number': '',
                'qty': 1,
                'unit': 'EA',
                'rate': 0.0,
                'discount': 0.0,
                'discount_pct': 0.0,
                'tax': 18.0,
                'total': 0.0,
                'hsn_code': '',
                'serial_number': '',
                'has_warranty': False,
                'model': '',
                'warranty_period': '',
                'warranty_start_date': '',
            }]

    last_doc_settings_json = "null"
    if doc:
        if doc.table_columns:
            table_columns_json = json.dumps(doc.table_columns)
        else:
            table_columns_json = "null"
    else:
        last_doc = Document.objects.filter(type=default_type).order_by('-id').first()
        if last_doc:
            table_columns_json = json.dumps(last_doc.table_columns) if last_doc.table_columns else "null"
            last_doc_settings = {
                'show_gst': last_doc.show_gst,
                'split_gst': last_doc.split_gst,
                'place_of_supply': last_doc.place_of_supply,
                'numbering_mode': last_doc.numbering_mode,
                'discount_type': last_doc.discount_type,
                'discount_value': float(last_doc.discount_value),
                'terms_and_conditions': last_doc.terms_and_conditions,
                'enable_warranty': last_doc.enable_warranty,
                'repeat_header': last_doc.repeat_header,
                'show_payment_summary': last_doc.show_payment_summary,
                'currency': last_doc.currency,
            }
            last_doc_settings_json = json.dumps(last_doc_settings)
        else:
            table_columns_json = "null"
            # ── Fallback to company-level defaults when no prior document exists ──
            try:
                _co = CompanyProfile.objects.first()
                if _co:
                    last_doc_settings = {
                        'show_gst': _co.gst_enabled,
                        'split_gst': False,
                        'place_of_supply': '21-Odisha',
                        'numbering_mode': 'auto',
                        'discount_type': 'none',
                        'discount_value': 0.0,
                        'terms_and_conditions': None,
                        'enable_warranty': False,
                        'repeat_header': False,
                        'show_payment_summary': True,
                        'currency': _co.default_currency or 'INR',
                    }
                    last_doc_settings_json = json.dumps(last_doc_settings)
            except Exception:
                pass

    if is_conversion:
        next_number = NumberingService.generate_document_number(target_type)
    else:
        next_number = doc.number if doc else NumberingService.generate_document_number(default_type)
    
    milestones_json = "[]"
    if doc and doc.payment_milestones:
        try:
            parsed = json.loads(doc.payment_milestones)
            while isinstance(parsed, str):
                parsed = json.loads(parsed)
            milestones_json = json.dumps(parsed)
        except Exception:
            milestones_json = "[]"

    company = CompanyProfile.objects.first()

    effective_source_doc = source_document or (doc.source_document if doc else None)
    ref_inv_no = ''
    ref_inv_dt = ''
    if default_type in ['CRN', 'DBN']:
        if effective_source_doc and effective_source_doc.type == 'INV':
            ref_inv_no = effective_source_doc.number
            ref_inv_dt = effective_source_doc.date.strftime('%Y-%m-%d') if effective_source_doc.date else ''
        elif doc and doc.original_invoice_number:
            ref_inv_no = doc.original_invoice_number
            ref_inv_dt = doc.original_invoice_date.strftime('%Y-%m-%d') if doc.original_invoice_date else ''

    existing_applied_notes = []
    if doc and doc.type == 'INV':
        for adj in doc.note_adjustments_as_invoice.select_related('note').all():
            existing_applied_notes.append({
                'note_id': adj.note.id,
                'number': adj.note.number,
                'amount': float(adj.amount),
                'max_amount': float(adj.amount + adj.note.unadjusted_amount),
                'unadjusted_amount': float(adj.amount + adj.note.unadjusted_amount),
            })
    existing_applied_notes_json = json.dumps(existing_applied_notes)

    # Latest non-empty terms & conditions per document type (used to prefill new documents)
    last_terms_by_type = {}
    for dt_code, _ in Document.DOCUMENT_TYPES:
        prev_doc = (
            Document.objects.filter(type=dt_code)
            .exclude(terms_and_conditions__isnull=True)
            .exclude(terms_and_conditions='')
            .order_by('-id')
            .first()
        )
        if prev_doc and prev_doc.terms_and_conditions:
            last_terms_by_type[dt_code] = prev_doc.terms_and_conditions
    last_terms_by_type_json = json.dumps(last_terms_by_type)

    return render(request, 'documents/document_create.html', {
        'contacts': contacts,
        'recent_docs': recent_docs,
        'doc': doc,
        'source_order': source_order,
        'matched_contact': matched_contact,
        'source_document': effective_source_doc,
        'source_invoice_number': ref_inv_no,
        'source_invoice_date': ref_inv_dt,
        'note_reason': doc.note_reason if doc else '',
        'is_conversion': is_conversion,
        'default_type': default_type,
        'existing_items_json': json.dumps(existing_items),
        'existing_applied_notes_json': existing_applied_notes_json,
        'table_columns_json': table_columns_json,
        'last_doc_settings_json': last_doc_settings_json,
        'last_terms_by_type_json': last_terms_by_type_json,
        'milestones_json': milestones_json,
        'document_types': Document.DOCUMENT_TYPES,
        'company': company,
        'next_number': next_number,
        'currency_choices': Document.CURRENCY_CHOICES,
    })

@require_permission('DOCUMENTS', 'write')
def create_document(request):
    req_type = request.GET.get('type', 'QTN').upper()
    if req_type == 'PI':
        req_type = 'PRO'
    elif req_type == 'DC':
        req_type = 'CHL'
    return document_form(request, default_type=req_type)

@require_permission('DOCUMENTS', 'write')
def create_quotation(request):
    return document_form(request, default_type='QTN')

@require_permission('DOCUMENTS', 'write')
def create_invoice(request):
    return document_form(request, default_type='INV')

@require_permission('DOCUMENTS', 'write')
def edit_document(request, document_id):
    doc = get_object_or_404(Document, id=document_id)
    return document_form(request, doc)

# ─── Product Create API ───────────────────────────────────────────────────────
@require_permission('DOCUMENTS', 'write')
def create_product_api(request):
    if request.method == 'POST':
        try:
            import re, uuid
            data = json.loads(request.body)
            name = (data.get('name') or '').strip()
            if not name:
                return JsonResponse({'success': False, 'error': 'Product name is required'})

            sku = (data.get('sku') or '').strip()
            # Auto-generate a unique SKU if not provided
            if not sku:
                base = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')[:20]
                suffix = uuid.uuid4().hex[:6].upper()
                sku = f"{base}-{suffix}"
                # Ensure uniqueness (extremely unlikely collision, but be safe)
                while Product.objects.filter(sku=sku).exists():
                    sku = f"{base}-{uuid.uuid4().hex[:6].upper()}"

            price            = data.get('price', 0) or 0
            tax_rate         = data.get('tax_rate', 18.0) or 18.0
            hsn_code         = (data.get('hsn_code') or '').strip() or None
            description      = (data.get('description') or '').strip() or None
            unit             = (data.get('unit') or 'Nos').strip() or 'Nos'
            warranty_months  = int(data.get('warranty_months') or 12)

            product = Product.objects.create(
                name=name,
                sku=sku,
                selling_price=price,
                tax_rate=tax_rate,
                hsn_code=hsn_code,
                description=description,
                unit=unit,
                warranty_months=warranty_months,
            )

            return JsonResponse({
                'success': True,
                'product': {
                    'id': product.id,
                    'name': product.name,
                    'sku': product.sku,
                    'unit': product.unit,
                    'price': str(product.selling_price),
                    'tax_rate': str(product.tax_rate),
                    'hsn_code': product.hsn_code or '',
                    'description': product.description or '',
                    'warranty_months': product.warranty_months,
                }
            })
        except Exception as e:
            return JsonResponse({'success': False, 'error': str(e)})
    return JsonResponse({'success': False, 'error': 'Invalid request'})


# ─── All Products API (for Browse Modal) ─────────────────────────────────────
@require_permission('DOCUMENTS', 'write')
def all_products_api(request):
    query = request.GET.get('q', '').strip()
    products = Product.objects.all().order_by('name')
    if query:
        from django.db.models import Q
        products = products.filter(
            Q(name__icontains=query) | Q(sku__icontains=query) | Q(category__icontains=query)
        )
    data = [
        {
            'id': p.id,
            'name': p.name,
            'sku': getattr(p, 'sku', ''),
            'unit': getattr(p, 'unit', 'EA'),
            'category': getattr(p, 'category', '') or '',
            'price': str(p.selling_price) if hasattr(p, 'selling_price') else '0.00',
            'tax_rate': str(p.tax_rate),
            'stock': str(p.current_stock),
            'hsn_code': p.hsn_code or '',
            'description': p.description or '',
            'warranty_months': getattr(p, 'warranty_months', 12) or 12,
        }
        for p in products
    ]
    return JsonResponse(data, safe=False)


@require_permission('DOCUMENTS', 'write')
def cost_sheet(request):
    if request.method == 'POST':
        items_data = request.POST.get('items_json')
        try:
            items = json.loads(items_data)
            quotation_items = []
            for item in items:
                tax_rate = 18.0
                product_id = item.get('product_id')
                if product_id:
                    try:
                        product = Product.objects.get(id=product_id)
                        tax_rate = float(product.tax_rate)
                    except Product.DoesNotExist:
                        pass
                rate = float(item.get('selling_price', 0))
                qty = float(item.get('qty', 1))
                
                hsn_val = product.hsn_code if product_id else ''
                quotation_items.append({
                    'product_id': product_id,
                    'name': item.get('name', ''),
                    'qty': qty,
                    'rate': rate,
                    'discount': 0.0,
                    'tax': tax_rate,
                    'total': qty * rate * (1 + tax_rate / 100.0),
                    'hsn_code': hsn_val,
                })
            
            request.session['seeded_quotation_items'] = quotation_items
            messages.success(request, "Cost sheet calculated successfully! Seeded quotation creation flow.")
            return redirect('create_quotation')
        except Exception as e:
            messages.error(request, f"Error processing cost sheet: {e}")
            
    products = Product.objects.all().order_by('name')
    return render(request, 'documents/cost_sheet.html', {
        'products': products,
    })

@require_POST
@require_permission('DOCUMENTS', 'write')
def send_to_tracker_api(request, document_id):
    try:
        from tracker.models import Order as TrackerOrder, Product as TrackerProduct
        from core.models import DocumentLink
        from django.contrib.contenttypes.models import ContentType

        doc = get_object_or_404(Document, id=document_id)
        data = json.loads(request.body) if request.body else {}
        order_number = data.get('order_number', '').strip() or doc.po_reference_number or doc.number
        customer_phone = data.get('customer_phone', '').strip() or (doc.contact.phone if doc.contact else '') or 'N/A'

        if not order_number:
            return JsonResponse({'success': False, 'error': 'Order Number could not be determined.'})

        if doc.is_in_tracker:
            return JsonResponse({'success': False, 'error': f'This document is already linked to Tracker Order "{doc.tracker_order.order_number}".'})

        if TrackerOrder.objects.filter(order_number=order_number).exists():
            order_number = f"{order_number}-TRK"

        # Create Order
        tracker_order = TrackerOrder.objects.create(
            order_number=order_number,
            customer_name=doc.contact.name if doc.contact else 'Customer',
            customer_phone=customer_phone,
            created_by=request.user,
            remark=f"Imported from {doc.get_type_display()} {doc.number}"
        )

        # Create Products
        sl_no = 1
        is_approved_pi = (doc.type == 'PRO' and doc.status == 'Approved')
        for item in doc.items.all().order_by('id'):
            qty = item.quantity if item.quantity else Decimal('1.00')
            rate = item.unit_price if item.unit_price else Decimal('0.00')
            tax_rate = item.tax_rate if item.tax_rate else Decimal('18.00')
            total_inc = item.total if item.total else (qty * rate * (1 + tax_rate / Decimal('100.00')))
            selling_inc = (total_inc / qty) if qty else rate

            TrackerProduct.objects.create(
                order=tracker_order,
                sl_no=sl_no,
                item_name=item.name or (item.product.name if item.product else 'Product'),
                make_or_model=item.model or item.part_number or '',
                description=item.description or '',
                quantity=int(qty) if qty == int(qty) else max(1, int(qty)),
                uom=item.unit or 'Pcs',
                selling_price_ex_gst=rate,
                gst_percentage=tax_rate,
                selling_price_inc_gst=selling_inc,
                customer_stage='PI_GIVEN' if is_approved_pi else None,
                created_by=request.user
            )
            sl_no += 1

        # Create DocumentLink
        order_ct = ContentType.objects.get_for_model(TrackerOrder)
        doc_ct = ContentType.objects.get_for_model(Document)
        DocumentLink.objects.get_or_create(
            source_type=order_ct,
            source_id=str(tracker_order.id),
            target_type=doc_ct,
            target_id=str(doc.id),
            defaults={'link_type': 'order_document'}
        )

        from django.urls import reverse
        return JsonResponse({
            'success': True, 
            'url': reverse('tracker:order_detail', args=[tracker_order.id])
        })
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})


@require_permission('DOCUMENTS', 'read')
def search_payments_for_document_api(request, document_id):
    """Search existing payments that can be linked to this document."""
    from payments.models import Payment
    doc = get_object_or_404(Document, id=document_id)
    q = request.GET.get('q', '').strip()
    
    payments = Payment.objects.select_related('contact').all().order_by('-date', '-id')
    if q:
        payments = payments.filter(
            Q(contact__name__icontains=q) |
            Q(document_ref__icontains=q) |
            Q(reference_number__icontains=q) |
            Q(notes__icontains=q) |
            Q(amount__icontains=q)
        )
    
    results = []
    for pmt in payments[:50]:
        results.append({
            'id': pmt.id,
            'amount': float(pmt.amount),
            'date': pmt.date.strftime('%d %b %Y') if pmt.date else '',
            'payment_mode': pmt.payment_mode,
            'reference_number': pmt.reference_number or '',
            'document_ref': pmt.document_ref or '',
            'contact_name': pmt.contact.name if pmt.contact else '',
            'notes': pmt.notes or '',
            'is_current_doc': pmt.document_ref == doc.number,
        })
    return JsonResponse({'success': True, 'payments': results})


@require_POST
@require_permission('DOCUMENTS', 'write')
def link_payment_to_document_api(request, document_id):
    """Link an existing payment to a document."""
    from payments.models import Payment
    doc = get_object_or_404(Document, id=document_id)
    try:
        data = json.loads(request.body)
        payment_id = data.get('payment_id')
        if not payment_id:
            return JsonResponse({'success': False, 'error': 'payment_id is required'})
        
        payment = get_object_or_404(Payment, id=payment_id)
        payment.document_ref = doc.number
        payment.save()
        return JsonResponse({'success': True, 'message': f'Payment of ₹{payment.amount:,.2f} linked to {doc.number}.'})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})


import csv
from django.http import HttpResponse

@require_permission('DOCUMENTS', 'read')
def document_export_csv(request):
    """Export documents list to CSV."""
    doc_types = request.GET.getlist('type')
    doc_types = [t for t in doc_types if t]
    query = request.GET.get('q', '').strip()
    date_from = request.GET.get('date_from', '')
    date_to = request.GET.get('date_to', '')
    sort_by = request.GET.get('sort_by', '-id')
    
    docs = Document.objects.select_related('contact')
    
    if doc_types:
        docs = docs.filter(type__in=doc_types)

    if query:
        from django.db.models import Q
        
        matching_categories = list(Product.objects.filter(
            Q(name__icontains=query) | Q(sku__icontains=query) | Q(description__icontains=query)
        ).exclude(category__isnull=True).exclude(category='').values_list('category', flat=True).distinct())

        docs = docs.filter(
            Q(number__icontains=query) |
            Q(contact__name__icontains=query) |
            Q(items__product__name__icontains=query) |
            Q(items__product__sku__icontains=query) |
            Q(items__product__description__icontains=query) |
            Q(items__name__icontains=query) |
            Q(items__description__icontains=query) |
            Q(items__product__category__in=matching_categories) |
            Q(items__product__category__icontains=query)
        ).distinct()

    if date_from:
        docs = docs.filter(date__gte=date_from)
    if date_to:
        docs = docs.filter(date__lte=date_to)

    allowed_sorts = ['date', '-date', 'grand_total', '-grand_total', '-id', 'type', '-type', 'contact__name', '-contact__name', 'status', '-status']
    if sort_by not in allowed_sorts:
        sort_by = '-id'
    docs = docs.order_by(sort_by)

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="documents_export.csv"'
    
    writer = csv.writer(response)
    writer.writerow(['Date', 'Number', 'Type', 'Contact', 'Status', 'Taxable Value', 'Total Tax', 'Grand Total', 'Paid Amount', 'Remaining Amount', '% Paid'])
    
    for doc in docs:
        writer.writerow([
            doc.date.strftime('%d-%b-%Y') if doc.date else '',
            doc.number,
            doc.get_type_display(),
            doc.contact.name if doc.contact else '',
            doc.status,
            doc.subtotal,
            doc.tax_total,
            doc.grand_total,
            doc.amount_paid,
            doc.balance_due,
            f"{doc.payment_percentage}%",
        ])
        
    return response


STATE_CODES = {
    '01': '01-Jammu & Kashmir', '02': '02-Himachal Pradesh', '03': '03-Punjab', '04': '04-Chandigarh',
    '05': '05-Uttarakhand', '06': '06-Haryana', '07': '07-Delhi', '08': '08-Rajasthan', '09': '09-Uttar Pradesh',
    '10': '10-Bihar', '11': '11-Sikkim', '12': '12-Arunachal Pradesh', '13': '13-Nagaland', '14': '14-Manipur',
    '15': '15-Mizoram', '16': '16-Tripura', '17': '17-Meghalaya', '18': '18-Assam', '19': '19-West Bengal',
    '20': '20-Jharkhand', '21': '21-Odisha', '22': '22-Chhattisgarh', '23': '23-Madhya Pradesh', '24': '24-Gujarat',
    '26': '26-Dadra & Nagar Haveli and Daman & Diu', '27': '27-Maharashtra', '29': '29-Karnataka', '30': '30-Goa',
    '31': '31-Lakshadweep', '32': '32-Kerala', '33': '33-Tamil Nadu', '34': '34-Puducherry', '35': '35-Andaman & Nicobar Islands',
    '36': '36-Telangana', '37': '37-Andhra Pradesh', '38': '38-Ladakh'
}

def normalize_place_of_supply(val):
    if not val:
        return '21-Odisha'
    val = str(val).strip()
    # If user puts only digits, e.g. "24" or "7"
    if val.isdigit():
        code = val.zfill(2)
        return STATE_CODES.get(code, val)
    # If code + hyphen without full name, e.g. "24-"
    if len(val) >= 2 and val[:2].isdigit() and val[:2] in STATE_CODES:
        if val.endswith('-') or len(val) == 2:
            return STATE_CODES[val[:2]]
    return val


@login_required
@require_permission('DOCUMENTS', 'edit')
def update_place_of_supply_api(request, document_id):
    """Quick API to update place of supply for a document."""
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            raw_pos = data.get('place_of_supply', '').strip()
            if not raw_pos:
                return JsonResponse({'success': False, 'error': 'Place of supply cannot be empty.'}, status=400)
            place_of_supply = normalize_place_of_supply(raw_pos)
            doc = get_object_or_404(Document, id=document_id)
            doc.place_of_supply = place_of_supply
            doc.save(update_fields=['place_of_supply', 'updated_at'])
            return JsonResponse({'success': True, 'place_of_supply': doc.place_of_supply})
        except Exception as e:
            return JsonResponse({'success': False, 'error': str(e)}, status=400)
    return JsonResponse({'success': False, 'error': 'Invalid method'}, status=405)


@login_required
@require_permission('DOCUMENTS', 'edit')
def update_quotation_asked_by_api(request, document_id):
    """Quick API to update quotation asked by for a document."""
    if request.method == 'POST':
        try:
            data = json.loads(request.body)
            quotation_asked_by = data.get('quotation_asked_by', '').strip() or None
            doc = get_object_or_404(Document, id=document_id)
            doc.quotation_asked_by = quotation_asked_by
            doc.save(update_fields=['quotation_asked_by', 'updated_at'])
            return JsonResponse({'success': True, 'quotation_asked_by': doc.quotation_asked_by or ''})
        except Exception as e:
            return JsonResponse({'success': False, 'error': str(e)}, status=400)
    return JsonResponse({'success': False, 'error': 'Invalid method'}, status=405)


# ─── E-Way Bill & Shipment Tracking APIs ──────────────────────────────────────
@login_required
@require_permission('DOCUMENTS', 'read')
def export_eway_bill_json(request, document_id):
    """
    Exports a downloadable Indian NIC E-Way Bill JSON file for https://ewaybillgst.gov.in.
    """
    from .services import EWayBillService
    doc = get_object_or_404(Document, id=document_id)

    distance = request.GET.get('distance') or request.POST.get('distance') or '0'
    vehicle_number = request.GET.get('vehicle_number') or request.POST.get('vehicle_number')
    transporter_id = request.GET.get('transporter_id') or request.POST.get('transporter_id')
    from_pincode = request.GET.get('from_pincode') or request.POST.get('from_pincode')
    to_pincode = request.GET.get('to_pincode') or request.POST.get('to_pincode')

    data = EWayBillService.generate_nic_json(
        doc,
        custom_distance=distance,
        vehicle_number=vehicle_number,
        transporter_id=transporter_id,
        from_pincode=from_pincode,
        to_pincode=to_pincode
    )

    response = HttpResponse(
        json.dumps(data, indent=2),
        content_type='application/json'
    )
    clean_number = re.sub(r'[^A-Za-z0-9_-]', '_', doc.number)
    response['Content-Disposition'] = f'attachment; filename="EWayBill_{clean_number}.json"'
    return response


@login_required
@require_permission('DOCUMENTS', 'edit')
def update_tracking_api(request, document_id):
    """
    Updates courier partner, tracking/AWB number, and shipment status.
    """
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid method'}, status=405)

    doc = get_object_or_404(Document, id=document_id)
    try:
        data = json.loads(request.body) if request.content_type == 'application/json' else request.POST
        courier_partner = (data.get('courier_partner') or 'OTHER').strip()
        tracking_number = (data.get('tracking_number') or '').strip()
        tracking_status = (data.get('tracking_status') or 'Booked').strip()
        custom_tracking_url = (data.get('custom_tracking_url') or '').strip()

        doc.courier_partner = courier_partner
        if tracking_number:
            doc.transport_doc_no = tracking_number
        doc.tracking_status = tracking_status
        doc.custom_tracking_url = custom_tracking_url
        doc.save(update_fields=['courier_partner', 'transport_doc_no', 'tracking_status', 'custom_tracking_url', 'updated_at'])

        from .services import TrackingService
        tracking_url = TrackingService.get_tracking_url(courier_partner, doc.transport_doc_no, doc.custom_tracking_url)
        carrier_name = TrackingService.CARRIERS.get(courier_partner, {}).get('name', courier_partner)

        return JsonResponse({
            'success': True,
            'courier_partner': courier_partner,
            'carrier_name': carrier_name,
            'tracking_number': doc.transport_doc_no or '',
            'custom_tracking_url': doc.custom_tracking_url or '',
            'tracking_status': doc.tracking_status,
            'tracking_url': tracking_url,
        })
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)


def get_exchange_rate_api(request):
    """
    Returns live exchange rate for a given currency to INR.
    GET params:
        currency: (e.g. 'USD', 'EUR', 'GBP')
        date: (optional, 'YYYY-MM-DD')
    """
    currency = request.GET.get('currency', 'USD').strip().upper()
    date_str = request.GET.get('date', '').strip()
    doc_date = None
    if date_str:
        try:
            from datetime import date
            doc_date = date.fromisoformat(date_str)
        except Exception:
            pass

    from .forex import get_live_exchange_rate
    rate = get_live_exchange_rate(currency, 'INR', for_date=doc_date)
    return JsonResponse({
        'success': True,
        'currency': currency,
        'target_currency': 'INR',
        'rate': float(rate),
        'formatted_rate': f"1 {currency} = ₹{rate:.2f} INR",
    })


@login_required
@require_permission('DOCUMENTS', 'edit')
def upload_eway_bill_api(request, document_id):
    """
    Uploads an E-Way Bill file and optional number/date for a document.
    Also automatically creates an EDMS document and links it via DocumentLink
    so it shows in the EDMS module and the document trail.
    """
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)

    doc = get_object_or_404(Document, id=document_id)
    eway_file = request.FILES.get('eway_bill_file')
    eway_number = (request.POST.get('eway_bill') or '').strip()
    eway_date_str = (request.POST.get('eway_bill_date') or '').strip()

    if not eway_file and not eway_number:
        return JsonResponse({'success': False, 'error': 'Please select an E-Way Bill file or enter the E-Way Bill number.'}, status=400)

    try:
        update_fields = ['updated_at', 'eway_bill_not_required']
        doc.eway_bill_not_required = False

        if eway_number:
            doc.eway_bill = eway_number
            update_fields.append('eway_bill')

        if eway_date_str:
            from django.utils.dateparse import parse_date
            parsed_d = parse_date(eway_date_str)
            if parsed_d:
                doc.eway_bill_date = parsed_d
                update_fields.append('eway_bill_date')

        if eway_file:
            doc.eway_bill_file = eway_file
            update_fields.append('eway_bill_file')

        doc.save(update_fields=update_fields)

        # ─── Auto-sync to EDMS & Link via DocumentLink ───────────────────
        edms_doc_id = None
        if eway_file:
            try:
                from edms.models import EDMSDocument, EDMSDocumentCategory
                from edms.services.document_service import DocumentService
                from core.models import DocumentLink
                from django.contrib.contenttypes.models import ContentType

                eway_category, _ = EDMSDocumentCategory.objects.get_or_create(
                    name='E-Way Bill',
                    defaults={'description': 'Government E-Way Bills for goods movement and transport'}
                )

                doc_type_label = doc.get_type_display() if hasattr(doc, 'get_type_display') else doc.type
                title = f"E-Way Bill - {doc.number}"
                if eway_number:
                    title += f" ({eway_number})"

                edms_data = {
                    'title': title,
                    'description': f"E-Way Bill for {doc_type_label} #{doc.number}",
                    'category': eway_category,
                    'document_type': EDMSDocument.DOCTYPE_FINANCIAL,
                    'reference_number': eway_number or doc.number,
                    'invoice_number': doc.number,
                    'invoice_date': doc.date,
                    'issue_date': doc.eway_bill_date or doc.date,
                    'contact_vendor': doc.contact,
                    'party_name': doc.contact.name if doc.contact else '',
                    'amount': doc.grand_total,
                    'access_level': EDMSDocument.ACCESS_INTERNAL,
                    'approval_status': EDMSDocument.APPROVAL_APPROVED,
                }

                # Reset file cursor before passing to service
                eway_file.seek(0)
                edms_doc, _ = DocumentService.create_document(
                    validated_data=edms_data,
                    uploaded_file=eway_file,
                    user=request.user,
                    request=request,
                )
                edms_doc_id = str(edms_doc.id)

                # Link EDMS document to commercial document
                doc_ct = ContentType.objects.get_for_model(Document)
                edms_ct = ContentType.objects.get_for_model(EDMSDocument)

                DocumentLink.objects.get_or_create(
                    source_type=doc_ct,
                    source_id=str(doc.id),
                    target_type=edms_ct,
                    target_id=str(edms_doc.id),
                    defaults={
                        'link_type': 'supporting',
                        'created_by': request.user,
                    }
                )
            except Exception as edms_err:
                import logging
                logging.getLogger('documents').warning("Auto-sync to EDMS failed: %s", edms_err)

        from django.urls import reverse
        download_url = reverse('generate_pdf', args=[doc.id]) + '?download=1'
        preview_url = reverse('generate_pdf', args=[doc.id])

        return JsonResponse({
            'success': True,
            'message': 'E-Way Bill uploaded and linked successfully.',
            'download_url': download_url,
            'preview_url': preview_url,
            'eway_bill': doc.eway_bill or '',
            'edms_doc_id': edms_doc_id,
        })
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)


@login_required
@require_permission('DOCUMENTS', 'edit')
def skip_eway_bill_api(request, document_id):
    """
    Marks E-Way Bill as not required for this document and returns download URL.
    """
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Invalid request method.'}, status=405)

    doc = get_object_or_404(Document, id=document_id)
    try:
        doc.eway_bill_not_required = True
        doc.save(update_fields=['eway_bill_not_required', 'updated_at'])

        from django.urls import reverse
        download_url = reverse('generate_pdf', args=[doc.id]) + '?download=1'
        preview_url = reverse('generate_pdf', args=[doc.id])

        return JsonResponse({
            'success': True,
            'message': 'E-Way Bill marked as not required.',
            'download_url': download_url,
            'preview_url': preview_url,
        })
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)

# ─── Installation Certificate ─────────────────────────────────────────────────

@require_POST
@require_permission('DOCUMENTS', 'read')
def save_installation_certificate(request, document_id):
    """
    Create or update the InstallationCertificate record for a document.
    Returns JSON with the print URL on success.
    """
    doc = get_object_or_404(Document, id=document_id)
    data = json.loads(request.body)

    date_of_installation = data.get('date_of_installation', '')
    installed_by = data.get('installed_by', '').strip()
    inspected_by = data.get('inspected_by', '').strip()
    place_of_installation = data.get('place_of_installation', '').strip()
    project_name = data.get('project_name', '').strip()
    site_address = data.get('site_address', '').strip()
    working_details = data.get('working_details', '').strip()
    remarks = data.get('remarks', '').strip()
    custom_cert_number = data.get('custom_certificate_number', '').strip()
    company_contact = data.get('company_contact', '').strip()
    company_email = data.get('company_email', '').strip()
    company_address = data.get('company_address', '').strip()

    if not date_of_installation or not installed_by:
        return JsonResponse({'success': False, 'error': 'Date of installation and technician name are required.'}, status=400)

    cert, _ = InstallationCertificate.objects.update_or_create(
        document=doc,
        defaults={
            'date_of_installation': date_of_installation,
            'installed_by': installed_by,
            'inspected_by': inspected_by or None,
            'place_of_installation': place_of_installation or None,
            'project_name': project_name or None,
            'site_address': site_address or None,
            'working_details': working_details or None,
            'remarks': remarks or None,
            'custom_certificate_number': custom_cert_number or None,
            'company_contact': company_contact or None,
            'company_email': company_email or None,
            'company_address': company_address or None,
        }
    )

    from django.urls import reverse
    return JsonResponse({
        'success': True,
        'print_url': reverse('print_installation_certificate', args=[document_id]),
        'pdf_url': reverse('download_installation_certificate', args=[document_id]),
    })


@require_permission('DOCUMENTS', 'read')
def print_installation_certificate(request, document_id):
    """
    Render the installation certificate as an HTML page (for browser print).
    """
    doc = get_object_or_404(
        Document.objects.select_related('contact').prefetch_related('items__product'),
        id=document_id,
    )
    try:
        cert = doc.installation_certificate
    except InstallationCertificate.DoesNotExist:
        return HttpResponse(
            "<h2 style='font-family:sans-serif;color:#c00;padding:40px;'>No installation certificate found for this document. "
            "Please fill in the certificate details first.</h2>", status=404
        )

    from documents.services import PDFService
    from config.models import CompanyProfile
    company = CompanyProfile.objects.first()

    context = {
        'doc': doc,
        'cert': cert,
        'company': company,
        'is_pdf': False,
        'header_address': getattr(company, 'header_address', '') or '',
        'auto_print': bool(request.GET.get('print')),
        **PDFService.asset_context(for_pdf=False),
    }
    return render(request, 'documents/installation_certificate.html', context)


@require_permission('DOCUMENTS', 'read')
def download_installation_certificate(request, document_id):
    """
    Generate and download the installation certificate as a PDF.
    """
    import weasyprint

    doc = get_object_or_404(
        Document.objects.select_related('contact').prefetch_related('items__product'),
        id=document_id,
    )
    try:
        cert = doc.installation_certificate
    except InstallationCertificate.DoesNotExist:
        return HttpResponse("No installation certificate found.", status=404)

    from documents.services import PDFService
    from config.models import CompanyProfile
    company = CompanyProfile.objects.first()

    context = {
        'doc': doc,
        'cert': cert,
        'company': company,
        'is_pdf': True,
        'header_address': getattr(company, 'header_address', '') or '',
        'auto_print': False,
        **PDFService.asset_context(for_pdf=True),
    }
    html_string = render_to_string('documents/installation_certificate.html', context, request=request)

    try:
        pdf_bytes = weasyprint.HTML(
            string=html_string,
            base_url=settings.BASE_DIR.as_uri() + "/",
        ).write_pdf()
        cert_num = getattr(cert, 'certificate_number', '') or f"OD-ICWC-{doc.number}"
        safe_number = cert_num.replace('-', '_').replace('/', '_')
        safe_contact = str(doc.contact.name).replace(' ', '_')
        filename = f"InstallationCertificate_{safe_number}_{safe_contact}.pdf"
        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response
    except Exception as e:
        return HttpResponse(f"<p>PDF generation failed: {e}</p><p>Please use the browser print option instead.</p>", status=500)


@require_permission('DOCUMENTS', 'read')
def form_installation_certificate(request, document_id):
    """
    Dedicated full-page form to view and edit Installation Certificate details.
    """
    doc = get_object_or_404(
        Document.objects.select_related('contact').prefetch_related('items__product'),
        id=document_id,
    )
    cert = getattr(doc, 'installation_certificate', None)
    return render(request, 'documents/installation_certificate_form.html', {
        'doc': doc,
        'cert': cert,
    })


# ─── Training Certificate Views ──────────────────────────────────────────────

@require_POST
@require_permission('DOCUMENTS', 'read')
def save_training_certificate(request, document_id):
    """
    Create or update the TrainingCertificate record for a document.
    Returns JSON with the print URL on success.
    """
    doc = get_object_or_404(Document, id=document_id)
    data = json.loads(request.body)

    date_of_training = data.get('date_of_training', '')
    trained_by = data.get('trained_by', '').strip()
    inspected_by = data.get('inspected_by', '').strip()
    place_of_training = data.get('place_of_training', '').strip()
    project_name = data.get('project_name', '').strip()
    site_address = data.get('site_address', '').strip()
    training_details = data.get('training_details', '').strip()
    remarks = data.get('remarks', '').strip()
    custom_cert_number = data.get('custom_certificate_number', '').strip()
    company_contact = data.get('company_contact', '').strip()
    company_email = data.get('company_email', '').strip()
    company_address = data.get('company_address', '').strip()

    if not date_of_training or not trained_by:
        return JsonResponse({'success': False, 'error': 'Date of training and trainer name are required.'}, status=400)

    TrainingCertificate.objects.update_or_create(
        document=doc,
        defaults={
            'date_of_training': date_of_training,
            'trained_by': trained_by,
            'inspected_by': inspected_by or None,
            'place_of_training': place_of_training or None,
            'project_name': project_name or None,
            'site_address': site_address or None,
            'training_details': training_details or None,
            'remarks': remarks or None,
            'custom_certificate_number': custom_cert_number or None,
            'company_contact': company_contact or None,
            'company_email': company_email or None,
            'company_address': company_address or None,
        }
    )

    from django.urls import reverse
    return JsonResponse({
        'success': True,
        'print_url': reverse('print_training_certificate', args=[document_id]),
        'pdf_url': reverse('download_training_certificate', args=[document_id]),
    })


@require_permission('DOCUMENTS', 'read')
def print_training_certificate(request, document_id):
    """
    Render the training certificate as an HTML page (for browser print).
    """
    doc = get_object_or_404(
        Document.objects.select_related('contact').prefetch_related('items__product'),
        id=document_id,
    )
    try:
        cert = doc.training_certificate
    except TrainingCertificate.DoesNotExist:
        return HttpResponse(
            "<h2 style='font-family:sans-serif;color:#c00;padding:40px;'>No training certificate found for this document. "
            "Please fill in the certificate details first.</h2>", status=404
        )

    install_cert = None
    try:
        install_cert = doc.installation_certificate
    except InstallationCertificate.DoesNotExist:
        pass

    from documents.services import PDFService
    from config.models import CompanyProfile
    company = CompanyProfile.objects.first()

    context = {
        'doc': doc,
        'cert': cert,
        'install_cert': install_cert,
        'company': company,
        'is_pdf': False,
        'header_address': getattr(company, 'header_address', '') or '',
        'auto_print': bool(request.GET.get('print')),
        **PDFService.asset_context(for_pdf=False),
    }
    return render(request, 'documents/training_certificate.html', context)


@require_permission('DOCUMENTS', 'read')
def download_training_certificate(request, document_id):
    """
    Generate and download the training certificate as a PDF.
    """
    import weasyprint

    doc = get_object_or_404(
        Document.objects.select_related('contact').prefetch_related('items__product'),
        id=document_id,
    )
    try:
        cert = doc.training_certificate
    except TrainingCertificate.DoesNotExist:
        return HttpResponse("No training certificate found.", status=404)

    install_cert = None
    try:
        install_cert = doc.installation_certificate
    except InstallationCertificate.DoesNotExist:
        pass

    from documents.services import PDFService
    from config.models import CompanyProfile
    company = CompanyProfile.objects.first()

    context = {
        'doc': doc,
        'cert': cert,
        'install_cert': install_cert,
        'company': company,
        'is_pdf': True,
        'header_address': getattr(company, 'header_address', '') or '',
        'auto_print': False,
        **PDFService.asset_context(for_pdf=True),
    }
    html_string = render_to_string('documents/training_certificate.html', context, request=request)

    try:
        pdf_bytes = weasyprint.HTML(
            string=html_string,
            base_url=settings.BASE_DIR.as_uri() + "/",
        ).write_pdf()
        cert_num = getattr(cert, 'certificate_number', '') or f"OD-TC-{doc.number}-001"
        safe_number = cert_num.replace('-', '_').replace('/', '_')
        safe_contact = str(doc.contact.name).replace(' ', '_')
        filename = f"TrainingCertificate_{safe_number}_{safe_contact}.pdf"
        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response
    except Exception as e:
        return HttpResponse(f"<p>PDF generation failed: {e}</p><p>Please use the browser print option instead.</p>", status=500)


@require_permission('DOCUMENTS', 'read')
def form_training_certificate(request, document_id):
    """
    Dedicated full-page form to view and edit Training Certificate details.
    """
    doc = get_object_or_404(
        Document.objects.select_related('contact').prefetch_related('items__product'),
        id=document_id,
    )
    cert = None
    try:
        cert = doc.training_certificate
    except TrainingCertificate.DoesNotExist:
        pass

    install_cert = None
    try:
        install_cert = doc.installation_certificate
    except InstallationCertificate.DoesNotExist:
        pass

    # Build default cert number preview when no TrainingCertificate exists yet
    default_cert_number = TrainingCertificate(document=doc).certificate_number

    return render(request, 'documents/training_certificate_form.html', {
        'doc': doc,
        'cert': cert,
        'install_cert': install_cert,
        'default_cert_number': default_cert_number,
        'default_company_contact': TrainingCertificate.DEFAULT_COMPANY_CONTACT,
        'default_company_email': TrainingCertificate.DEFAULT_COMPANY_EMAIL,
        'default_company_address': TrainingCertificate.DEFAULT_COMPANY_ADDRESS,
    })


# ─── Credit Note & Debit Note APIs ──────────────────────────────────────────────

@require_permission('DOCUMENTS', 'read')
def api_customer_unadjusted_notes(request, contact_id):
    """
    Returns all unadjusted Credit Notes and Debit Notes for the specified customer.
    When editing an existing invoice (invoice_id passed), any note amounts
    already allocated/adjusted against that invoice are included as available/applied.
    """
    try:
        contact = get_object_or_404(Contact, id=contact_id)
        invoice_param = request.GET.get('invoice_id') or request.GET.get('exclude_id')
        current_invoice_id = int(invoice_param) if (invoice_param and str(invoice_param).isdigit()) else None

        from django.db.models import Q
        base_filter = Q(contact=contact, type__in=['CRN', 'DBN']) & ~Q(status='Cancelled')
        if current_invoice_id:
            qs = Document.objects.filter(
                base_filter & (Q(is_adjusted=False) | Q(note_adjustments_as_note__invoice_id=current_invoice_id))
            ).distinct().order_by('-date', '-id')
        else:
            qs = Document.objects.filter(
                base_filter & Q(is_adjusted=False)
            ).order_by('-date', '-id')

        credit_notes = []
        debit_notes = []
        total_credit = Decimal('0.00')
        total_debit = Decimal('0.00')

        for doc in qs:
            current_inv_adj = Decimal('0.00')
            if current_invoice_id:
                inv_adj = doc.note_adjustments_as_note.filter(invoice_id=current_invoice_id).first()
                if inv_adj:
                    current_inv_adj = inv_adj.amount

            unadj = doc.unadjusted_amount + current_inv_adj
            if unadj <= 0:
                continue

            ref_no = doc.ref_invoice_display or ''
            ref_dt = doc.ref_invoice_date_display.strftime('%d %b %Y') if doc.ref_invoice_date_display else ''

            item_data = {
                'id': doc.id,
                'number': doc.number,
                'type': doc.type,
                'type_display': 'Credit Note' if doc.type == 'CRN' else 'Debit Note',
                'date': doc.date.strftime('%Y-%m-%d') if doc.date else '',
                'date_formatted': doc.date.strftime('%d %b %Y') if doc.date else '',
                'grand_total': float(doc.grand_total),
                'adjusted_amount': float(doc.adjusted_amount),
                'unadjusted_amount': float(unadj),
                'already_applied': float(current_inv_adj),
                'is_applied': current_inv_adj > 0,
                'ref_invoice_number': ref_no,
                'ref_invoice_date': ref_dt,
                'note_reason': doc.note_reason or '',
                'preview_url': reverse('document_preview', args=[doc.id]),
            }

            if doc.type == 'CRN':
                credit_notes.append(item_data)
                total_credit += unadj
            else:
                debit_notes.append(item_data)
                total_debit += unadj

        return JsonResponse({
            'success': True,
            'contact_id': contact.id,
            'contact_name': contact.name,
            'total_credit_available': float(total_credit),
            'total_debit_outstanding': float(total_debit),
            'credit_notes_count': len(credit_notes),
            'debit_notes_count': len(debit_notes),
            'credit_notes': credit_notes,
            'debit_notes': debit_notes,
        })
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


@require_permission('DOCUMENTS', 'read')
def api_customer_invoices(request, contact_id):
    """
    Returns recent Invoices for the specified customer.
    Used when creating a Credit Note or Debit Note to pick the original invoice.
    """
    try:
        contact = get_object_or_404(Contact, id=contact_id)
        invoices_qs = Document.objects.filter(
            contact=contact,
            type='INV',
        ).exclude(status='Cancelled').prefetch_related('items').order_by('-date', '-id')[:60]

        invoices = []
        for inv in invoices_qs:
            items_summary = []
            for itm in inv.items.all():
                gross = float(itm.quantity) * float(itm.unit_price)
                pct = round((float(itm.discount) / gross * 100), 2) if gross > 0 else 0
                items_summary.append({
                    'product_id': itm.product_id or '',
                    'name': itm.name or '',
                    'description': itm.description or '',
                    'part_number': itm.part_number or '',
                    'qty': float(itm.quantity),
                    'unit': itm.unit or 'EA',
                    'rate': float(itm.unit_price),
                    'discount': float(itm.discount),
                    'discount_pct': pct,
                    'tax': float(itm.tax_rate),
                    'total': float(itm.total),
                    'hsn_code': itm.hsn_code or '',
                })

            invoices.append({
                'id': inv.id,
                'number': inv.number,
                'date': inv.date.strftime('%Y-%m-%d') if inv.date else '',
                'date_formatted': inv.date.strftime('%d %b %Y') if inv.date else '',
                'grand_total': float(inv.grand_total),
                'net_grand_total': float(inv.net_grand_total),
                'amount_paid': float(inv.amount_paid),
                'balance_due': float(inv.balance_due),
                'status': inv.status,
                'items': items_summary,
            })

        return JsonResponse({
            'success': True,
            'contact_id': contact.id,
            'invoices': invoices,
        })
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


@require_permission('DOCUMENTS', 'write')
def api_adjust_note(request):
    """
    Adjust an unadjusted Credit Note or Debit Note against an Invoice.
    POST params: note_id, invoice_id, amount (optional), notes (optional)
    """
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Method not allowed'}, status=405)

    try:
        from documents.models import NoteAdjustment
        note_id = request.POST.get('note_id')
        invoice_id = request.POST.get('invoice_id')
        notes = request.POST.get('notes', '').strip()

        if not note_id or not invoice_id:
            return JsonResponse({'success': False, 'error': 'note_id and invoice_id are required'}, status=400)

        note = get_object_or_404(Document, id=note_id, type__in=['CRN', 'DBN'])
        invoice = get_object_or_404(Document, id=invoice_id, type='INV')

        if note.contact_id != invoice.contact_id:
            return JsonResponse({'success': False, 'error': 'Both documents must belong to the same customer.'}, status=400)

        unadj = note.unadjusted_amount
        if unadj <= 0:
            return JsonResponse({'success': False, 'error': f'{note.get_type_display()} {note.number} has no unadjusted balance remaining.'}, status=400)

        amt_str = request.POST.get('amount', '').strip()
        if amt_str:
            try:
                adj_amt = Decimal(amt_str)
            except Exception:
                return JsonResponse({'success': False, 'error': 'Invalid amount value.'}, status=400)
        else:
            adj_amt = min(unadj, invoice.balance_due) if invoice.balance_due > 0 else unadj

        if adj_amt <= 0:
            return JsonResponse({'success': False, 'error': 'Adjustment amount must be greater than zero.'}, status=400)

        if adj_amt > unadj:
            return JsonResponse({'success': False, 'error': f'Adjustment amount (₹{adj_amt:,.2f}) cannot exceed note unadjusted balance (₹{unadj:,.2f}).'}, status=400)

        adj_date_str = request.POST.get('adjustment_date', '').strip()
        adj_date = timezone.now().date()
        if adj_date_str:
            import datetime
            try:
                adj_date = datetime.date.fromisoformat(adj_date_str)
            except ValueError:
                return JsonResponse({'success': False, 'error': 'Invalid adjustment date.'}, status=400)

        adjustment = NoteAdjustment.objects.create(
            note=note,
            invoice=invoice,
            amount=adj_amt,
            adjustment_date=adj_date,
            notes=notes or f"Adjusted against {invoice.number}",
            created_by=request.user,
        )

        # Link documents in DocumentLink
        from core.models import DocumentLink
        from django.contrib.contenttypes.models import ContentType
        doc_ct = ContentType.objects.get_for_model(Document)
        DocumentLink.objects.get_or_create(
            source_type=doc_ct,
            source_id=note.id,
            target_type=doc_ct,
            target_id=invoice.id,
            defaults={'link_type': 'credit_note' if note.type == 'CRN' else 'debit_note'}
        )

        note.refresh_from_db()
        invoice.refresh_from_db()

        return JsonResponse({
            'success': True,
            'message': f'Successfully adjusted ₹{adj_amt:,.2f} from {note.number} to {invoice.number}.',
            'adjustment_id': adjustment.id,
            'note_unadjusted_amount': float(note.unadjusted_amount),
            'note_is_adjusted': note.is_adjusted,
            'invoice_balance_due': float(invoice.balance_due),
            'invoice_net_grand_total': float(invoice.net_grand_total),
        })
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=500)


@require_POST
@require_permission('DOCUMENTS', 'write')
def api_update_note_adjustment(request, adjustment_id):
    """
    Update adjustment_date, notes, and optionally the linked Credit/Debit Note's note_reason.
    """
    import datetime
    from documents.models import NoteAdjustment

    adjustment = get_object_or_404(NoteAdjustment.objects.select_related('note', 'invoice'), id=adjustment_id)

    adj_date_str = request.POST.get('adjustment_date', '').strip()
    if adj_date_str:
        try:
            adjustment.adjustment_date = datetime.date.fromisoformat(adj_date_str)
        except ValueError:
            return JsonResponse({'success': False, 'error': 'Invalid adjustment date format (expected YYYY-MM-DD).'}, status=400)

    if 'notes' in request.POST:
        adjustment.notes = request.POST.get('notes', '').strip() or None

    adjustment.save(update_fields=['adjustment_date', 'notes', 'updated_at'])

    if 'note_reason' in request.POST and adjustment.note:
        adjustment.note.note_reason = request.POST.get('note_reason', '').strip() or None
        adjustment.note.save(update_fields=['note_reason'])

    return JsonResponse({
        'success': True,
        'message': 'Adjustment details updated.',
        'adjustment_id': adjustment.id,
        'adjustment_date': adjustment.adjustment_date.isoformat() if adjustment.adjustment_date else '',
        'notes': adjustment.notes or '',
        'note_reason': (adjustment.note.note_reason or '') if adjustment.note else '',
    })


@require_permission('DOCUMENTS', 'read')
def api_contact_history(request, contact_id):
    """
    Returns full history for a selected customer or vendor:
    - Commercial Documents (Quotations, Invoices, PIs, POs, Challans, Credit/Debit Notes)
    - Payment Transactions
    - EDMS Documents
    - Financial KPI Totals (Invoiced, Paid, Outstanding)
    """
    try:
        from contacts.models import Contact
        from edms.models import EDMSDocument
        from payments.models import Payment
        from django.urls import reverse
        from django.db.models import Sum
        from decimal import Decimal

        contact = get_object_or_404(Contact, id=contact_id)

        # Commercial documents
        docs_qs = Document.objects.filter(contact=contact).order_by('-date', '-id')
        documents = []
        for doc in docs_qs:
            documents.append({
                'id': doc.id,
                'number': doc.number or f"#{doc.id}",
                'type': doc.type,
                'type_display': doc.get_type_display(),
                'date': doc.date.strftime('%d %b %Y') if doc.date else '',
                'date_iso': doc.date.strftime('%Y-%m-%d') if doc.date else '',
                'status': doc.status,
                'grand_total': float(doc.grand_total or 0),
                'amount_paid': float(doc.amount_paid or 0),
                'balance_due': float(doc.balance_due or 0),
                'preview_url': reverse('document_preview', args=[doc.id]),
            })

        # Payment transactions
        payments_qs = Payment.objects.filter(contact=contact).order_by('-date', '-id')
        payments = []
        for p in payments_qs:
            payments.append({
                'id': p.id,
                'date': p.date.strftime('%d %b %Y') if p.date else '',
                'amount': float(p.amount or 0),
                'payment_mode': str(p.payment_mode or ''),
                'reference_number': p.reference_number or '',
                'document_ref': p.document_ref or '',
                'notes': p.notes or '',
            })

        # EDMS documents
        edms_docs = []
        try:
            edms_qs = EDMSDocument.objects.filter(contact_vendor=contact).order_by('-created_at')[:30]
            for ed in edms_qs:
                edms_docs.append({
                    'id': ed.id,
                    'title': ed.title or 'Untitled',
                    'category': ed.category.name if ed.category else '',
                    'date': ed.issue_date.strftime('%d %b %Y') if ed.issue_date else ed.created_at.strftime('%d %b %Y'),
                    'status': ed.approval_status or '',
                    'detail_url': reverse('edms:document_detail', args=[ed.id]),
                })
        except Exception:
            pass

        # Financial totals
        inv_total = docs_qs.filter(type='INV', status='Approved').aggregate(t=Sum('grand_total'))['t'] or Decimal('0.00')
        unlinked_pi_total = sum(
            Decimal(str(pi.grand_total or 0)) for pi in docs_qs.filter(type='PRO', status='Approved')
            if not pi.has_linked_invoice
        )
        total_invoiced = float(inv_total + unlinked_pi_total)
        total_paid = float(payments_qs.aggregate(t=Sum('amount'))['t'] or Decimal('0.00'))
        outstanding = float(Decimal(str(total_invoiced)) - Decimal(str(total_paid)))

        return JsonResponse({
            'success': True,
            'contact': {
                'id': contact.id,
                'name': contact.name,
                'contact_type': contact.contact_type,
                'phone': contact.phone or '',
                'email': contact.email or '',
                'gstin': contact.gstin or '',
                'pan': contact.pan or '',
                'address': contact.address or '',
            },
            'summary': {
                'total_documents': len(documents),
                'total_payments': len(payments),
                'total_edms': len(edms_docs),
                'total_invoiced': total_invoiced,
                'total_paid': total_paid,
                'outstanding': outstanding,
            },
            'documents': documents,
            'payments': payments,
            'edms_documents': edms_docs,
        })
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=500)



