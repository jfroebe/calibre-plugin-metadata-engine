"""GUI companion for explicit Calibre feedback; installed as a separate ZIP."""

from calibre.customize import InterfaceActionBase


class MetadataFeedbackAction(InterfaceActionBase):
    """Register the separate feedback interface action with Calibre."""

    name = "Metadata Engine Feedback"
    description = "Record selected sources, applied metadata and manual corrections"
    author = "Jason Froebe"
    version = (0, 1, 0)
    minimum_calibre_version = (9, 15, 0)
    supported_platforms = ["windows", "osx", "linux"]
    actual_plugin = "calibre_plugins.metadata_engine_feedback.ui:FeedbackAction"
