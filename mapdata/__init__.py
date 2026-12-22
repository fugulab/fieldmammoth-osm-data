"""Build FieldMammoth's bundled label data and search index from OpenStreetMap."""

ATTRIBUTION = "© OpenStreetMap contributors"
LICENSE = "ODbL 1.0"


class MapdataError(Exception):
    """An expected failure. The command line prints the message without a traceback."""
