"""Download ids arriving from the data page.

The page builds ``?path=`` with ``URLSearchParams``, which encodes a space
as ``+``. Decoding that with ``unquote`` (instead of ``unquote_plus``) left
the plus in the path, the file lookup missed, and the download button
stopped before asking the browser to save.
"""

from doris.routes.media import media_id_from_query


def test_form_encoded_space_becomes_a_space():
    raw = (
        "usb:portable:DORIS/2026-12-09_DorisHawaiiDock3/"
        "System+Logs/dive_record/dive_0031.json"
    )
    assert media_id_from_query(raw) == (
        "usb:portable:DORIS/2026-12-09_DorisHawaiiDock3/"
        "System Logs/dive_record/dive_0031.json"
    )


def test_percent_encoded_space_becomes_a_space():
    raw = "usb:portable:DORIS/dives/20261208%20-%20dorishawaiidock3/dive_0031.json"
    assert media_id_from_query(raw) == (
        "usb:portable:DORIS/dives/20261208 - dorishawaiidock3/dive_0031.json"
    )


def test_literal_plus_in_a_name_stays_a_plus():
    # URLSearchParams encodes a real '+' as %2B, and a space as '+'.
    assert media_id_from_query("notes%2Bextra.txt") == "notes+extra.txt"


def test_missing_query_value_is_empty():
    assert media_id_from_query(None) == ""
    assert media_id_from_query("") == ""
