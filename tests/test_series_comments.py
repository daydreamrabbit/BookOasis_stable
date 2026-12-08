import contextlib
import sqlite3
from unittest.mock import patch

import pytest
from flask import Flask

from services import rating_service


def test_comment_is_unique_per_user_and_work():
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT);
        INSERT INTO users VALUES (1, 'Reader'), (2, 'Second');
    """)
    context = {}
    prefix = rating_service.KEY_PREFIXES['general'] + 'work:'
    app = Flask(__name__)
    with app.test_request_context(), patch('database.connection', side_effect=lambda _: contextlib.nullcontext(db)), \
            patch.object(rating_service.store, 'connection', side_effect=lambda _: contextlib.nullcontext(db)), \
            patch.object(rating_service, '_scope', return_value=(prefix, 1)) as scope:
        result = rating_service.series_comments('general', context, {'text': 'Review', 'rating': 4.5})
        assert result['written']
        assert result['comments'] == [{'author': 'Reader', 'text': 'Review', 'rating': 4.5, 'user_id': 1}]
        with pytest.raises(rating_service.RatingRefused) as duplicate:
            rating_service.series_comments('general', context, {'text': 'Again', 'rating': 4})
        assert duplicate.value.status == 409
        scope.return_value = (prefix, 2)
        assert not rating_service.series_comments('general', context)['written']
        with pytest.raises(rating_service.RatingRefused):
            rating_service.series_comments('general', context, {'text': 'Invalid', 'rating': True})
        assert len(rating_service.series_comments('general', context, delete=True)['comments']) == 1
        scope.return_value = (prefix, 1)
        assert not rating_service.series_comments('general', context, delete=True)['comments']
        assert not rating_service.series_comments('general', context)['written']
    db.close()
