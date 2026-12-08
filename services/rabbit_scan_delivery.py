"""Deliver committed scan results to the native metadata collector."""
from builtin_providers.rabbit import RabbitPluginsMetadataProvider, collection_history
from services.media_settings_service import MediaSettingsService


def deliver(db_type, payload):
    from tools.scanner.engine import (
        _make_metadata_scan_progress_callback, _publish_plugin_metadata_changes,
    )

    if not MediaSettingsService.is_enabled():
        return True

    report = _make_metadata_scan_progress_callback(db_type, payload)

    def report_item(event, **details):
        # The hook finishes its pass before the caller knows whether an
        # individual series still needs a retry. Publish the final status below.
        if report and event not in ('completed', 'failed', 'retry_pending'):
            report(event, **details)

    try:
        with collection_history.track_delivery(payload['scan_delivery_id']) as attempt:
            result = RabbitPluginsMetadataProvider().on_scan_completed(
                db_type, {**payload, '_rabbit_progress_callback': report_item})
        acknowledged = result.get('success') is True and not attempt.retry_needed
        stats = dict(result.get('stats') or {})
        stats['scheduled_retries'] = attempt.scheduled_retries
        if acknowledged and payload.get('scan_delivery_attempt', 1) > 1:
            # The previous process could have committed metadata immediately
            # before publishing its cache revision.
            stats['book_cache_refresh_required'] = True
        _publish_plugin_metadata_changes(db_type, {**result, 'stats': stats})
    except Exception as error:
        if report:
            report('failed', reason=f'{type(error).__name__}: {error}')
        raise
    if report and not result.get('skipped'):
        if acknowledged:
            report('completed', **stats)
        elif result.get('success') is True:
            # The pass finished, but a series hit a provider failure or a busy
            # lock and the delivery is retried. The result message says
            # "completed", so it must not be shown as the cause.
            report('retry_pending', **stats)
        else:
            # Only the plugin's error text; its message is a generic Korean
            # sentence. The engine redacts this before Scan Activity shows it.
            report('failed', **{**stats, 'reason': str(result.get('error') or '')})
    if result.get('success') is True and attempt.retry_at:
        from services.scan_delivery import RetryAt
        return RetryAt(attempt.retry_at)
    return acknowledged
