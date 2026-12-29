from django.urls import path
from . import views

urlpatterns = [
    # List of all documents
    path('', views.document_list, name='document_list'),
    path('export/', views.document_export_csv, name='document_export_csv'),

    # New document form
    path('new/', views.create_document, name='create_document'),
    path('offline/', views.offline_document_view, name='document_offline'),
    
    # New quotation / invoice form
    path('cost-sheet/',    views.cost_sheet,       name='cost_sheet'),
    path('quotation/new/', views.create_quotation, name='create_quotation'),
    path('invoice/new/',   views.create_invoice,   name='create_invoice'),

    # Preview wrapper page
    path('<int:document_id>/',         views.document_preview,      name='document_detail'),
    path('<int:document_id>/preview/', views.document_preview,      name='document_preview'),
    path('<int:document_id>/change-status/', views.change_document_status, name='change_document_status'),
    path('<int:document_id>/toggle-skip-reminder/', views.toggle_skip_reminder, name='toggle_skip_reminder'),

    # Raw HTML render (used inside iframe)
    path('<int:document_id>/html/',    views.document_html_preview,  name='document_html_preview'),

    # JSON data for sidebar preview card
    path('<int:document_id>/preview-data/', views.document_preview_data, name='document_preview_data'),

    # Edit document
    path('<int:document_id>/edit/',    views.edit_document,          name='edit_document'),

    # Delete document (Admin / Accountant only)
    path('<int:document_id>/delete/',  views.delete_document,        name='delete_document'),

    # Final PDF download
    path('<int:document_id>/pdf/',     views.generate_pdf,           name='generate_pdf'),

    # PDF Print (generates PDF server-side, embeds, auto-triggers print dialog)
    path('<int:document_id>/print/',   views.print_pdf,              name='print_pdf'),

    # Public Secure Document Viewer & PDF Download (Signed Token, No Login Needed)
    path('v/<str:token>/',             views.public_document_view,   name='public_document_view'),

    # Email document directly with PDF attachment API
    path('api/<int:document_id>/send-email/', views.email_document_api,  name='email_document_api'),

    # Document Bundle Transfer (Mode B: Export / Import .oddoc)
    path('<int:document_id>/export-bundle/', views.export_document_bundle_view, name='export_document_bundle'),
    path('import-bundle/',                   views.import_document_bundle_view, name='import_document_bundle'),

    # Product search API
    path('api/search-products/',       views.search_products,        name='search_products'),

    # Product create API
    path('api/create-product/',        views.create_product_api,     name='create_product_api'),

    # All products API (for browse modal)
    path('api/all-products/',          views.all_products_api,       name='all_products_api'),

    # Send document to tracking dashboard API
    path('api/<int:document_id>/send-to-tracker/', views.send_to_tracker_api, name='send_to_tracker_api'),

    # Next number API
    path('api/next-number/', views.get_next_number_api, name='get_next_number_api'),

    # PO Goods Receiving APIs
    path('api/<int:document_id>/po-items/', views.get_po_items_api, name='get_po_items_api'),
    path('api/<int:document_id>/receive-po-items/', views.receive_po_items_api, name='receive_po_items_api'),

    # Quick update Place of Supply API
    path('api/<int:document_id>/update-place-of-supply/', views.update_place_of_supply_api, name='update_place_of_supply_api'),
    path('api/<int:document_id>/update-quotation-asked-by/', views.update_quotation_asked_by_api, name='update_quotation_asked_by_api'),

    # Link existing payment APIs
    path('api/<int:document_id>/search-payments/', views.search_payments_for_document_api, name='search_payments_for_document_api'),
    path('api/<int:document_id>/link-payment/', views.link_payment_to_document_api, name='link_payment_to_document_api'),

    # E-Way Bill & Shipment Tracking APIs
    path('<int:document_id>/export-eway-json/', views.export_eway_bill_json, name='export_eway_bill_json'),
    path('api/<int:document_id>/update-tracking/', views.update_tracking_api, name='update_tracking_api'),
    path('api/<int:document_id>/upload-eway-bill/', views.upload_eway_bill_api, name='upload_eway_bill_api'),
    path('api/<int:document_id>/skip-eway-bill/', views.skip_eway_bill_api, name='skip_eway_bill_api'),

    # Forex Live Exchange Rate API
    path('api/exchange-rate/', views.get_exchange_rate_api, name='get_exchange_rate_api'),

    # Installation Certificate
    path('api/<int:document_id>/save-installation-certificate/', views.save_installation_certificate, name='save_installation_certificate'),
    path('<int:document_id>/installation-certificate/', views.print_installation_certificate, name='print_installation_certificate'),
    path('<int:document_id>/installation-certificate/pdf/', views.download_installation_certificate, name='download_installation_certificate'),
    path('<int:document_id>/installation-certificate/form/', views.form_installation_certificate, name='form_installation_certificate'),

    # Training Certificate
    path('api/<int:document_id>/save-training-certificate/', views.save_training_certificate, name='save_training_certificate'),
    path('<int:document_id>/training-certificate/', views.print_training_certificate, name='print_training_certificate'),
    path('<int:document_id>/training-certificate/pdf/', views.download_training_certificate, name='download_training_certificate'),
    path('<int:document_id>/training-certificate/form/', views.form_training_certificate, name='form_training_certificate'),

    # Credit Note & Debit Note APIs
    path('api/customer/<int:contact_id>/unadjusted-notes/', views.api_customer_unadjusted_notes, name='api_customer_unadjusted_notes'),
    path('api/customer/<int:contact_id>/invoices/', views.api_customer_invoices, name='api_customer_invoices'),
    path('api/adjust-note/', views.api_adjust_note, name='api_adjust_note'),
    path('api/note-adjustment/<int:adjustment_id>/update/', views.api_update_note_adjustment, name='api_update_note_adjustment'),

    # Party/Vendor/Customer History & Related Documents API
    path('api/contact/<int:contact_id>/history/', views.api_contact_history, name='api_contact_history'),
    path('api/customer/<int:contact_id>/history/', views.api_contact_history, name='api_customer_history'),
    path('api/customer/<int:contact_id>/recent-bills/', views.api_contact_history, name='api_customer_recent_bills'),
]
