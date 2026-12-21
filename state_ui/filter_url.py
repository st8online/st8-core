# Copyright (c) 2026 ООО «СТЭЙТ-Софт»
# ST8 Source Available License 1.0
# SPDX-License-Identifier: LicenseRef-ST8-SSAL-1.0

"""Share applied table filters through the current page URL."""

import logging
import json
from urllib.parse import parse_qsl, urlencode

import panel as pn
from bson import json_util
from redis.exceptions import RedisError

from app_db import save_user_filter_state


FILTER_QUERY_KEY = "filters"
FILTER_URL_VERSION = 1


def read_filter_url(page_name, location=None):
    """Return a page's filter snapshot, or None when the URL has no valid one."""
    location = location if location is not None else pn.state.location
    if location is None or not page_name:
        return None
    # Panel parses JSON query parameters into dictionaries. Synchronizing
    # ?page=... may then write the dictionary back using Python repr.
    encoded = location.query_params.get(FILTER_QUERY_KEY)
    try:
        if isinstance(encoded, dict):
            payload = json_util.loads(json.dumps(encoded))
        elif isinstance(encoded, str):
            payload = json_util.loads(encoded)
        else:
            return None
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict) or (
        payload.get("version") != FILTER_URL_VERSION
        or payload.get("page") != page_name
        or not isinstance(payload.get("values"), list)
    ):
        return None
    return payload["values"]


def write_filter_url(page_name, filter_state, location=None):
    """Replace only the filter parameter, preserving the page and other query data."""
    location = location if location is not None else pn.state.location
    if location is None or not page_name:
        return
    payload = json_util.dumps(
        {"version": FILTER_URL_VERSION, "page": page_name, "values": filter_state},
        ensure_ascii=False,
        separators=(",", ":"),
    )
    params = [
        (key, value)
        for key, value in parse_qsl(location.search.lstrip("?"), keep_blank_values=True)
        if key != FILTER_QUERY_KEY
    ]
    params.append((FILTER_QUERY_KEY, payload))
    search = "?" + urlencode(params)
    if location.search != search:
        location.search = search


def clear_filter_url(location=None):
    """Remove a previous table's filter snapshot during menu navigation."""
    location = location if location is not None else pn.state.location
    if location is None:
        return
    params = [
        (key, value)
        for key, value in parse_qsl(location.search.lstrip("?"), keep_blank_values=True)
        if key != FILTER_QUERY_KEY
    ]
    search = "?" + urlencode(params) if params else ""
    if location.search != search:
        location.search = search


def cache_url_filters(user_id, page_name, collection_name, filter_state):
    """Make successfully loaded URL filters the user's remembered filters."""
    if not user_id:
        return
    try:
        save_user_filter_state(user_id, page_name, collection_name, filter_state)
    except (RedisError, RuntimeError, TypeError, ValueError) as error:
        logging.getLogger(__name__).warning("Saving URL filters failed: %s", error)
