from django.urls import re_path
from django.urls import path
from django.views.generic import TemplateView, RedirectView
from django.urls import path, re_path

from .views import *
from .admin_dashboard import (
    admin_dashboard_overview_api,
    admin_dashboard_ai_api,
    admin_dashboard_payments_api,
    admin_dashboard_ads_api,
    admin_dashboard_pulse_api,
    admin_dashboard_events_api,
    admin_dashboard_journey_api,
    admin_dashboard_user_api,
)

from .admin_surveys_views import (
    admin_surveys_ops_view,
    api_admin_surveys_overview,
    api_admin_surveys_catalog,
    api_admin_surveys_export,
    api_admin_survey_details,
    api_admin_survey_attempts,
    api_admin_survey_visibility,
    api_admin_survey_flags,
    api_admin_delete_survey,
)

from .views_oauth import (
    yandex_start, yandex_callback
)

from . import crm_views
from askify_app.settings import DEBUG

from askify_service.views import telegram_magic_auth, telegram_code_auth, bot_generate_code, bot_generate_link
from askify_service.media_views import media_index, blog_view, blog_view_beacon, media_rss

from . import admin_db_views as dbv


urlpatterns = [
    path('', index, name='home'),

    path('dlya-prepodavateley/', for_prepods, name='for_prepods'),
    path('test-dlya-uchenikov/', dlya_uchenikov, name='dlya_uchenikov'),
    path('neyroset-dlya-testov/', neyroset_dlya_testov, name='neyroset_dlya_testov'),
    path('testy-dlya-medikov/', medicine_promo, name='medicine_promo'),
    path('about/', about, name='about'),

    path('api/quick-register/', quick_register_api, name='api_quick_register'),
    path('register/', register_view, name='register'),
    path('login/', login_view, name='login'),
    path('logout/', logout_view, name='logout'),
    path('blocked_view/', blocked_view, name='blocked_view'),

    path('create/', page_create_survey, name='create'),
    re_path(r'^create/\)+$', RedirectView.as_view(url='/create/', permanent=False)),
    path('api-create-survey/', ManageSurveysView.as_view(), name='api-create-survey'),
    path('api-non-auth/create-survey/', GenerationSurveysView.as_view(), name='api-create-survey'),

    path('survey/<str:survey_id>/download/', download_survey_pdf, name='download-survey_pdf'),
    path('result/<str:survey_id>/', result_view, name='result'),
    path('result/<uuid:survey_id>/download/', download_results_pdf, name='download-results_pdf'),

    path('c/<str:survey_id>/', main_test_card, name='preview_test'),
    path('t/<str:survey_id>/', take_test, name='take_test'),
    path('c/<str:survey_id>/result/', redirect_to_dashboard, name='preview_test_inside'),
    path('c/<str:survey_id>/dashboard/', view_results, name='preview_test_result'),
    path('api/surveys/<uuid:survey_id>/questions/<int:question_index>/delete/', survey_delete_question, name='survey_delete_question'),
    path('api/surveys/<uuid:survey_id>/questions/add/', survey_add_question, name='survey_add_question'),
    path('api/surveys/<uuid:survey_id>/title/', api_update_survey_title, name='api_update_survey_title'),
    path('api/surveys/<uuid:survey_id>/questions/save/', api_save_question, name='api_save_question'),
    path('api/surveys/<uuid:survey_id>/questions/<int:question_index>/delete/', survey_delete_question, name='survey_delete_question'),
    path('api/surveys/<uuid:survey_id>/regenerate/', api_regenerate_survey, name='api_regenerate_survey'),
    path("api/recent-surveys/", api_public_recent_surveys, name="api_recent_surveys"),

    path('api/ad/v1/<str:survey_id>/', get_survey_ad, name='get_survey_ad'),

    path('exchange/', exchange_view, name='exchange_main'),
    path('api/survey-details/<uuid:survey_id>/', get_survey_details_api, name='api_get_survey_details'),

    path('register-view/<str:survey_id>/', register_survey_view, name='register_survey_view'),
    path('api/surveys/<uuid:survey_id>/toggle-answers/', toggle_answers, name='toggle-answers'),
    path('api/t/<str:survey_id>/submit/', submit_answers, name='submit_answers'),
    path('api/t/<str:survey_id>/start/', start_attempt, name='start_attempt'),
    path('api/t/<str:survey_id>/event/', attempt_event, name='attempt_event'),
    path('api/surveys/<uuid:survey_id>/settings/', api_update_survey_settings, name='api_update_survey_settings'),
    path('api/c/<uuid:survey_id>/result/export/excel/', export_results_to_excel, name='export_results_to_excel'),

    path('drop-survey/<str:survey_id>/', drop_survey, name='drop-survey'),
    path('history/', page_history_surveys, name='history'),
    path('api/history/search/', api_search_history, name='api_search_history'),
    path('api/get-history/', api_get_history, name='api_history'),
    path('load-more-surveys/', load_more_surveys, name='load-more-surveys'),
    path('api/history/summary/', api_history_summary, name='api_history_summary'),

    path('api/admin/block_ip/', block_ip_api, name='api_block_ip'),
    path('api/admin/promote_user/', promote_user_api, name='api_promote_user'),
    path('api/admin/add_api_key/', add_api_key_api, name='api_add_key'),
    path('api/admin/activate_api_key/', activate_api_key_api, name='api_activate_key'),
    path('admin/activate-key/', activate_api_key, name='activate_api_key'),
    path('api/admin/providers/health/', provider_health_api, name='api_provider_health'),
    path('api/admin/api-keys/save/', api_key_save_api, name='api_key_save'),
    path('api/admin/api-keys/<int:pk>/delete/', api_key_delete_api, name='api_key_delete'),
    path('api/admin/api-keys/<int:pk>/toggle/', api_key_toggle_api, name='api_key_toggle'),
    path('api/admin/api-keys/<int:pk>/test/', api_key_test_api, name='api_key_test'),
    path('api/admin/api-keys/cleanup/', api_key_cleanup_api, name='api_key_cleanup'),

    path('api/admin/delete-user/', api_admin_delete_user, name='api_admin_delete_user'),
    path('ops/surveys/', admin_surveys_ops_view, name='admin_surveys_ops'),
    path('api/admin/surveys/overview/', api_admin_surveys_overview, name='api_admin_surveys_overview'),
    path('api/admin/surveys/catalog/', api_admin_surveys_catalog, name='api_admin_surveys_catalog'),
    path('api/admin/surveys/export.csv', api_admin_surveys_export, name='api_admin_surveys_export'),
    path('api/admin/surveys/details/<str:survey_id>/', api_admin_survey_details, name='api_admin_survey_details'),
    path('api/admin/surveys/details/<str:survey_id>/attempts/', api_admin_survey_attempts, name='api_admin_survey_attempts'),
    path('api/admin/surveys/visibility/', api_admin_survey_visibility, name='api_admin_survey_visibility'),
    path('api/admin/surveys/flags/', api_admin_survey_flags, name='api_admin_survey_flags'),
    path('api/admin/surveys/delete/', api_admin_delete_survey, name='api_admin_delete_survey'),

    path('profile/<str:username>/', profile_view, name='profile'),
    path('profile/', redirect_to_profile, name='profile_redirect'),

    path('docs/<slug:slug>/', document_view, name='document_view'),
    path('media/', media_index, name='media_index'),
    path('media/rss.xml', media_rss, name='media_rss'),
    path('media/<slug:slug>/view/', blog_view_beacon, name='media_view_beacon'),
    path('media/<slug:slug>/', blog_view, name='media_view'),

    path('get_ip/', get_ip, name='get_ip'),

    path('api/payment/initiate/', PaymentInitiateView.as_view(), name='payment_initiate'),
    path('payment/', create_payment, name='payment'),
    path('payment/success/', PaymentSuccessView.as_view(), name='payment_success'),
    path('payment/fail/', PaymentSuccessView.as_view(), name='payment_fail'),
    path('api/validate-promo/', validate_promo_code_api, name='api_validate_promo'),

    path('secret-impersonate/<str:email>/', impersonate_user_view, name='impersonate_user'),

    path('api/get-demo-tests/', get_demo_tests),
    path('upload/', FileUploadView.as_view(), name='file_upload'),

    path('login/telegram/', phone_number_view, name='auth_telegram'),
    path('verify-code/', verify_code_view, name='verify_code'),

    path('api/ghost_disconnect/', terminate_session, name='ghost_disconnect'),

    path('api/user-profile/', user_profile_api, name='user_profile_api'),
    path('api/personal_charts/', personal_charts_data_api, name='personal_charts_api'),
    path('api/student_charts/', student_charts_data_api, name='student_charts_api'),
    path('api/test-charts/<uuid:survey_id>/', single_test_charts_api, name='single_test_charts_api'),
    path('api/admin-live-stats', api_admin_live_stats, name='api_admin_live_stats'),

    path('api/v1/signal-secure/', confirm_user, name='api_v1_signal_secure'),
    path('api/v2/signal-secure/', confirm_user_v2, name='api_v2_signal_secure'),
    path('api/v2/signal-secure/exchange_keys/', exchange_keys, name='api_v2_exchange_keys'),

    path('api/v2/one_click_auth/<str:token>/<str:token_hash>/', one_click_auth_view, name='one_click_auth'),
    path('api/transcribe-audio/', transcribe_audio_view, name='transcribe_audio'),

    path('block-user/<str:id_staff>/', block_by_staff_id, name='block_by_staff_id'),
    path('unblock-user/<str:id_staff>/', unblock_by_staff_id, name='unblock_by_staff_id'),
    path('block-ip/<str:ip_address>/', block_by_ip, name='block_ip'),
    path('unblock-ip/<str:ip_address>/', unblock_by_ip, name='unblock_ip'),

    path('verify-email/<str:token>/', verify_email, name='verify_email'),

    path('password_reset/', PasswordResetView.as_view(), name='password_reset'),
    path('password_reset_confirm/<uidb64>/<token>/', PasswordResetConfirmView.as_view(), name='password_reset_confirm'),
    path('password_reset_done/', password_reset_email, name='password_reset_done'),
    path('password_reset_complete/', password_reset_complete, name='password_reset_complete'),

    path('auth/', passwordless_auth_view, name='passwordless_auth'),
    path('auth/magic-link/<str:token>/', magic_link_login_view, name='magic_link_login'),

    path("auth/yandex/", yandex_start, name="yandex_login"),
    path("auth/yandex/callback/", yandex_callback, name="yandex_callback"),

    path('stats2975/', admin_stats, name='stats2975'),
    path('stats2975/crm/', user_ops_center_view, name='user_ops_center'),
    path('api/admin/search-users/', search_users_api, name='api_search_users'),
    path('api/admin/add-tests/', admin_add_tests_api, name='api_admin_add_tests'),
    path('api/admin/grant-premium/', admin_grant_premium_api, name='api_admin_grant_premium'),
    path('api/admin/set-payment-status/', admin_set_payment_status_api, name='api_admin_set_payment_status'),
    path('api/admin/user-details/<int:user_id>/', get_user_details_api, name='api_get_user_details'),
    path('api/admin/new-users/', get_new_users_api, name='api_get_new_users'),
    path('api/admin/send-manual-email/', send_manual_email_api, name='api_send_manual_email'),
    path('api/admin/dashboard/overview/', admin_dashboard_overview_api, name='api_admin_dashboard_overview'),
    path('api/admin/dashboard/ai/', admin_dashboard_ai_api, name='api_admin_dashboard_ai'),
    path('api/admin/dashboard/payments/', admin_dashboard_payments_api, name='api_admin_dashboard_payments'),
    path('api/admin/dashboard/ads/', admin_dashboard_ads_api, name='api_admin_dashboard_ads'),
    path('api/admin/dashboard/pulse/', admin_dashboard_pulse_api, name='api_admin_dashboard_pulse'),
    path('api/admin/dashboard/events/', admin_dashboard_events_api, name='api_admin_dashboard_events'),
    path('api/admin/dashboard/journey/', admin_dashboard_journey_api, name='api_admin_dashboard_journey'),
    path('api/admin/dashboard/user/', admin_dashboard_user_api, name='api_admin_dashboard_user'),
    path('unsubscribe/<str:signed_user_id>/', unsubscribe_view, name='unsubscribe'),
    path('email-preview/', preview_release_email, name='preview_release_email'),
    path('api/unisender/webhook/', unisender_webhook_view, name='unisender_webhook'),

    # ---------- CRM: пользователи, блокировки, рассылки (crm_views.py) ----------
    path('api/admin/crm/overview/', crm_views.crm_overview_api, name='api_crm_overview'),
    path('api/admin/crm/users/', crm_views.crm_users_api, name='api_crm_users'),
    path('api/admin/crm/users/<int:user_id>/', crm_views.crm_user_details_api, name='api_crm_user_details'),
    path('api/admin/crm/users/<int:user_id>/ips/', crm_views.crm_user_ips_api, name='api_crm_user_ips'),
    path('api/admin/crm/block/', crm_views.crm_block_api, name='api_crm_block'),
    path('api/admin/crm/unblock/', crm_views.crm_unblock_api, name='api_crm_unblock'),
    path('api/admin/crm/blocks/', crm_views.crm_blocks_api, name='api_crm_blocks'),

    path('api/admin/mailings/start/', crm_views.crm_mailing_start_api, name='api_start_mailing'),
    path('api/admin/mailings/history/', crm_views.crm_mailing_history_api, name='api_get_mailing_history'),
    path('api/admin/mailings/segments/', crm_views.crm_mailing_segments_api, name='api_mailing_segments'),
    path('api/admin/mailings/render/', crm_views.crm_mailing_render_api, name='api_mailing_render'),
    path('api/admin/mailings/test/', crm_views.crm_mailing_test_api, name='api_mailing_test'),
    path('api/admin/mailings/<int:mailing_id>/', crm_views.crm_mailing_detail_api, name='api_mailing_detail'),
    path('api/admin/mailings/<int:mailing_id>/control/', crm_views.crm_mailing_control_api, name='api_mailing_control'),

    path('secure/api/v1/ops/black-ops-launch/<str:secret>/', black_ops_launch, name='deploy_webhook'),
    path('healthz/', health_check_view, name='health_check'),

    path('api/bot/generate-login-code/', bot_generate_code),
    path('api/bot/generate-magic-link/', bot_generate_link),

    path("admin-traffic/", dbv.admin_traffic_live_view, name="admin_traffic_live"),
    path("api/admin/traffic/live/", dbv.api_admin_traffic_live, name="api_admin_traffic_live"),
    path("api/admin/db/snapshot/", dbv.api_admin_db_snapshot),
    path("api/admin/db/history/", dbv.api_admin_db_history),
    path("api/admin/db/activity/", dbv.api_admin_db_activity),
    path("api/admin/db/count/", dbv.api_admin_db_count),
    path("api/admin/db/statements/", dbv.api_admin_db_statements),
    path("api/admin/db/statements/reset/", dbv.api_admin_db_statements_reset),
    path("api/admin/perf/", dbv.api_admin_perf),

    path('auth/telegram/callback/<str:token>/', telegram_magic_auth, name='tg_magic_login'),
    path('auth/code/', telegram_code_auth, name='tg_code_login'),

    path('cache-compat.php', lambda r: HttpResponseForbidden()),
    path('admin-post.php', lambda r: HttpResponseForbidden()),
]
