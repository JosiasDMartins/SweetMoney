# finances/urls.py

from django.urls import path
from . import views
from finances.views import views_password_reset, views_backup

urlpatterns = [
    # === SETUP (must be first) ===
    path('setup/', views.initial_setup_view, name='initial_setup'),

    # === POST-UPDATE (locks the system until an update is finalized) ===
    path('post-update/', views.post_update_view, name='post_update'),
    path('post-update/retry/', views.post_update_retry, name='post_update_retry'),
    path('post-update/identify/', views.post_update_identify, name='post_update_identify'),
    path('post-update/choose-admin/', views.post_update_choose_admin, name='post_update_choose_admin'),
    path('post-update/step-data/', views.post_update_step_data, name='post_update_step_data'),
    path('post-update/save-emails/', views.post_update_save_emails, name='post_update_save_emails'),
    path('post-update/save-card-cycle/', views.post_update_save_card_cycle, name='post_update_save_card_cycle'),
    path('post-update/finalize/', views.post_update_finalize, name='post_update_finalize'),

    # === PWA ===
    path('offline/', views.offline_view, name='offline'),
    path('manifest.json', views.manifest_json, name='manifest_json'),
    path('serviceworker.js', views.service_worker, name='service_worker'),

    # === EXISTING ROUTES ===
    # General
    path('', views.dashboard_view, name='dashboard'),
    path('settings/', views.configuration_view, name='configuration'),
    path('whats-new/', views.whats_new_view, name='whats_new'),
    path('api/whats-new/dismiss/', views.dismiss_whats_new_ajax, name='dismiss_whats_new_ajax'),
    path('auth/logout/', views.logout_view, name='auth_logout'),
    path('auth/logged-out/', views.logout_success_view, name='logout_success'),
    
    # User Profile
    path('profile/', views.user_profile_view, name='user_profile'),

    # Admin Elevation
    path('elevate-to-admin/', views.elevate_to_admin_view, name='elevate_to_admin'),
    
    # Members (integrated into Settings page - configurations.html)
    path('members/', views.members_view, name='members'),  # Redirects to Settings for backward compatibility
    path('members/add/', views.add_member_view, name='member_add'),
    path('members/edit/<int:member_id>/', views.edit_member_view, name='member_edit'),
    path('members/remove/<int:member_id>/', views.remove_member_view, name='member_remove'), 
    
    # Investments
    path('investments/', views.investments_view, name='investments'),
    path('investments/add/', views.investment_add_view, name='investment_add'),
    path('investments/<int:investment_id>/', views.investment_detail_view, name='investment_detail'),
    path('api/investments/balance/', views.get_investment_balance_ajax, name='get_investment_balance_ajax'),
    path('api/investments/add/', views.add_investment_ajax, name='api_investments_add'),
    path('api/investments/edit/<int:investment_id>/', views.edit_investment_ajax, name='api_investments_edit'),
    path('api/investments/deposit/<int:investment_id>/', views.deposit_investment_ajax, name='api_investments_deposit'),
    path('api/investments/withdraw/<int:investment_id>/', views.withdraw_investment_ajax, name='api_investments_withdraw'),
    path('api/investments/list/', views.list_investments_ajax, name='api_investments_list'),
    path('api/investments/available-balance/', views.edit_available_balance_ajax, name='api_investments_edit_available_balance'),

    # Simulation Mode (isolated sandbox)
    path('simulations/', views.simulations_list_view, name='simulations'),
    path('simulations/<int:sim_id>/', views.simulation_dashboard_view, name='simulation_dashboard'),
    path('simulations/<int:sim_id>/flow-group/new/', views.simulation_flow_group_view, name='simulation_add_flow_group'),
    path('simulations/<int:sim_id>/flow-group/<int:group_id>/', views.simulation_flow_group_view, name='simulation_edit_flow_group'),
    path('api/simulations/create/', views.create_simulation_ajax, name='api_simulations_create'),
    path('api/simulations/<int:sim_id>/rename/', views.rename_simulation_ajax, name='api_simulations_rename'),
    path('api/simulations/<int:sim_id>/delete/', views.delete_simulation_ajax, name='api_simulations_delete'),
    path('api/simulations/<int:sim_id>/summary/', views.simulation_summary_ajax, name='api_simulations_summary'),
    path('api/simulations/<int:sim_id>/item/save/', views.save_simulation_item_ajax, name='api_simulations_item_save'),
    path('api/simulations/<int:sim_id>/item/delete/', views.delete_simulation_item_ajax, name='api_simulations_item_delete'),
    path('api/simulations/<int:sim_id>/item/reorder/', views.reorder_simulation_items_ajax, name='api_simulations_item_reorder'),
    path('api/simulations/<int:sim_id>/groups/reorder/', views.reorder_simulation_groups_ajax, name='api_simulations_groups_reorder'),
    path('api/simulations/<int:sim_id>/flow-group/<int:group_id>/delete/', views.delete_simulation_flow_group_ajax, name='api_simulations_group_delete'),
    path('api/simulations/<int:sim_id>/kids-group/<int:group_id>/toggle-realized/', views.toggle_simulation_kids_realized_ajax, name='api_simulations_kids_toggle_realized'),
    path('api/simulations/<int:sim_id>/credit-cards/create/', views.create_simulation_card_ajax, name='api_simulations_card_create'),
    path('api/simulations/<int:sim_id>/credit-cards/<int:card_id>/update/', views.update_simulation_card_ajax, name='api_simulations_card_update'),
    path('api/simulations/<int:sim_id>/credit-cards/<int:card_id>/toggle-paid/', views.toggle_simulation_card_paid_ajax, name='api_simulations_card_toggle_paid'),
    path('api/simulations/<int:sim_id>/investments/readonly/', views.list_simulation_readonly_investments_ajax, name='api_simulations_investments_readonly'),
    path('api/simulations/<int:sim_id>/investments/simulate-withdraw/', views.simulate_investment_withdrawal_ajax, name='api_simulations_investments_withdraw'),

    # Shopping Lists
    path('lists/', views.shop_lists_dashboard_view, name='shop_lists_dashboard'),
    path('list/new/', views.create_shop_list_view, name='add_shop_list'),
    path('list/<int:list_id>/edit/', views.edit_shop_list_view, name='edit_shop_list'),
    path('list/<int:list_id>/delete/', views.delete_shop_list_ajax, name='delete_shop_list_ajax'),
    path('list/<int:list_id>/clone/', views.clone_shop_list_ajax, name='clone_shop_list_ajax'),

    # Flow Group
    path('flow-group/new/', views.create_flow_group_view, name='add_flow_group'), 
    path('flow-group/<int:group_id>/edit/', views.edit_flow_group_view, name='edit_flow_group'),
    path('flow-group/<int:group_id>/delete/', views.delete_flow_group_view, name='delete_flow_group'),
    
    # Income/Receipts
    path('receipt/new/', views.add_receipt_view, name='add_receipt'),

    # ==== Ajax routes ====
    # Used for both Expense Group items and Income items
    path('api/flow-group/item/save/', views.save_flow_item_ajax, name='save_flow_item_ajax'),
    path('api/flow-group/item/delete/', views.delete_flow_item_ajax, name='delete_flow_item_ajax'),
    path('api/flow-group/item/reorder/', views.reorder_flow_items_ajax, name='reorder_flow_items_ajax'),

    # Toggle Kids group realized status
    path('api/kids-group/toggle-realized/', views.toggle_kids_group_realized_ajax, name='toggle_kids_group_realized_ajax'),

    # Toggle Credit Card group closed status
    path('api/credit-card/toggle-closed/', views.toggle_credit_card_closed_ajax, name='toggle_credit_card_closed_ajax'),

    # Credit card bill cycles + payment registry (v1.8.1)
    path('api/credit-card/closed-cycles/', views.list_credit_card_closed_cycles_ajax, name='list_credit_card_closed_cycles_ajax'),
    path('api/credit-card/mark-bill-paid/', views.mark_credit_card_bill_paid_ajax, name='mark_credit_card_bill_paid_ajax'),

    # Multi-currency menu (v1.8.0)
    path('api/currencies/add/', views.add_family_currency_ajax, name='add_family_currency_ajax'),
    path('api/currencies/remove/', views.remove_family_currency_ajax, name='remove_family_currency_ajax'),

    # Credit Cards dashboard box (v1.7.2)
    path('api/credit-cards/create/', views.create_credit_card_ajax, name='create_credit_card_ajax'),
    path('api/credit-cards/update/', views.update_credit_card_ajax, name='update_credit_card_ajax'),
    path('api/credit-cards/list/', views.list_credit_cards_ajax, name='list_credit_cards_ajax'),

    # Experimental Amazon Integration (v1.9.0)
    path('api/amazon/toggle-experimental/', views.toggle_experimental_amazon_ajax, name='toggle_experimental_amazon_ajax'),
    path('api/amazon/connections/', views.list_amazon_connections_ajax, name='list_amazon_connections_ajax'),
    path('api/amazon/connections/save/', views.save_amazon_connection_ajax, name='save_amazon_connection_ajax'),
    path('api/amazon/connections/<int:connection_id>/delete/', views.delete_amazon_connection_ajax, name='delete_amazon_connection_ajax'),
    path('api/amazon/connections/<int:connection_id>/import-cookies/', views.amazon_import_cookies_ajax, name='amazon_import_cookies_ajax'),
    path('api/amazon/connections/<int:connection_id>/login/', views.amazon_login_credentials_ajax, name='amazon_login_credentials_ajax'),
    path('api/amazon/connections/<int:connection_id>/submit-otp/', views.amazon_submit_otp_ajax, name='amazon_submit_otp_ajax'),
    path('api/amazon/connections/<int:connection_id>/test/', views.amazon_test_connection_ajax, name='amazon_test_connection_ajax'),
    path('api/amazon/connections/<int:connection_id>/sync/', views.amazon_sync_now_ajax, name='amazon_sync_now_ajax'),
    path('api/amazon/sync-status/<str:task_id>/', views.amazon_sync_status_ajax, name='amazon_sync_status_ajax'),
    path('api/amazon/payment-mappings/save/', views.amazon_map_payment_ajax, name='amazon_map_payment_ajax'),
    path('api/amazon/rematch/', views.amazon_rematch_unmatched_ajax, name='amazon_rematch_unmatched_ajax'),
    path('api/amazon/queue/<int:item_id>/resolve/', views.amazon_resolve_queue_item_ajax, name='amazon_resolve_queue_item_ajax'),

    # Toggle recurring FlowGroup and fixed Transaction status
    path('api/flowgroup/toggle-recurring/', views.toggle_flowgroup_recurring_ajax, name='toggle_flowgroup_recurring_ajax'),
    path('api/transaction/toggle-fixed/', views.toggle_transaction_fixed_ajax, name='toggle_transaction_fixed_ajax'),

    # Shopping Lists AJAX
    path('api/shop-list/item/save/', views.save_shop_list_item_ajax, name='save_shop_list_item_ajax'),
    path('api/shop-list/item/delete/', views.delete_shop_list_item_ajax, name='delete_shop_list_item_ajax'),
    path('api/shop-list/item/reorder/', views.reorder_shop_list_items_ajax, name='reorder_shop_list_items_ajax'),

    # Get balance summary for dashboard
    path('api/balance-summary/', views.get_balance_summary_ajax, name='get_balance_summary_ajax'),

    # Get YTD metrics for dashboard
    path('api/ytd-metrics/', views.get_ytd_metrics_ajax, name='get_ytd_metrics_ajax'),

    # Get available periods for dropdown
    path('api/periods/', views.get_periods_ajax, name='get_periods_ajax'),
    
    # Copy previous period data
    path('api/period/copy-previous/', views.copy_previous_period_ajax, name='copy_previous_period_ajax'),
    path('api/period/check-empty/', views.check_period_empty_ajax, name='check_period_empty_ajax'),

    # Create and validate periods
    path('api/period/validate-overlap/', views.validate_period_overlap_ajax, name='validate_period_overlap_ajax'),
    path('api/period/create/', views.create_period_ajax, name='create_period_ajax'),
    path('api/period/details/', views.get_period_details_ajax, name='get_period_details_ajax'),
    path('api/period/delete/', views.delete_period_ajax, name='delete_period_ajax'),
    
    # Reorder items at the dashboard
    path('ajax/reorder-flow-groups/', views.reorder_flow_groups_ajax, name='reorder_flow_groups_ajax'),
    path('ajax/reorder-income-items/', views.reorder_income_items_ajax, name='reorder_income_items_ajax'),

    # Bank Reconciliation
    path('bank-reconciliation/', views.bank_reconciliation_view, name='bank_reconciliation'),
    path('api/bank-balance/save/', views.save_bank_balance_ajax, name='save_bank_balance_ajax'),
    path('api/bank-balance/delete/', views.delete_bank_balance_ajax, name='delete_bank_balance_ajax'),
    path('api/reconciliation-summary/', views.get_bank_reconciliation_summary_ajax, name='get_reconciliation_summary_ajax'),
    path('api/reconciliation/toggle-mode/', views.toggle_reconciliation_mode_ajax, name='toggle_reconciliation_mode_ajax'),

    # Updates and git updates
    path('check-updates/', views.check_for_updates, name='check_updates'),
    path('check-updates/manual/', views.manual_check_updates, name='manual_check_updates'),
    path('apply-local-updates/', views.apply_local_updates, name='apply_local_updates'),
    path('download-github-update/', views.download_github_update, name='download_github_update'),
    path('skip-updates/', views.skip_updates, name='skip_updates'),

    # Admin password verification (for OTA updates)
    path('verify-admin-password/', views.verify_admin_password, name='verify_admin_password'),

    # Backup and Restore (moved to views_backup.py)
    path('create-backup/', views_backup.create_backup, name='create_backup'),
    path('download-backup/<str:filename>/', views_backup.download_backup, name='download_backup'),
    path('restore-backup/', views_backup.restore_backup, name='restore_backup'),

    #Notifications
    path('api/notifications/', views.get_notifications_ajax, name='get_notifications_ajax'),
    path('api/notifications/acknowledge/', views.acknowledge_notification_ajax, name='acknowledge_notification_ajax'),
    path('api/notifications/acknowledge-all/', views.acknowledge_all_notifications_ajax, name='acknowledge_all_notifications_ajax'),
    path('notifications/<int:notification_id>/unsubscribe/<str:token>/', views.unsubscribe_notification_email, name='unsubscribe_notification_email'),

    # Health check (for updater to verify server is running after restart)
    path('api/health-check/', views.health_check_api, name='health_check_api'),

    # Admin warning
    path('mark-admin-warning-seen/', views.mark_admin_warning_seen, name='mark_admin_warning_seen'),

    # Password Reset
    path('password-reset/', views_password_reset.password_reset_request, name='password_reset_request'),
    path('password-reset/verify/', views_password_reset.password_reset_verify, name='password_reset_verify'),
    path('password-reset/confirm/', views_password_reset.password_reset_confirm, name='password_reset_confirm'),
    path('password-reset/resend/', views_password_reset.password_reset_resend_code, name='password_reset_resend'),
]