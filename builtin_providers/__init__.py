"""Providers shipped with the Kiwiki application image."""

RABBIT_PROVIDER_ID = "rabbit_plugins"
BUNDLED_READING_PROVIDERS = {
    "statistics": "StatisticsMetadataProvider",
    "my_reading_summary": "MyReadingSummaryProvider",
}

# Sample plugins whose function the application now provides itself.  Discovery,
# sample install and sample update skip them so an upgraded plugin volume never
# shows a second menu or widget next to the built-in feature.  Their folders are
# left in place (removing plugins needs the operator).
SUPERSEDED_PLUGIN_IDS = {
    "book_rating": "ratings",
    "author_other_books": "author_books",
    "stats_dashboard": "statistics",
}


def superseded_feature(plugin_id):
    """Return the built-in feature that replaces this plugin id or file name, else None."""
    name = str(plugin_id or "").strip().casefold()
    if name.endswith(".py"):
        name = name[:-3]
    return SUPERSEDED_PLUGIN_IDS.get(name)
