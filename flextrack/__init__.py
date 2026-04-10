"""
FlexTrack — FSA/HSA receipt and reimbursement tracker.

Primary public surface:
    from flextrack.db     import FlexTrackDB
    from flextrack.store  import BlobStore
    from flextrack.models import ReceiptData, LineItem, Claim
    from flextrack.parsers import parse_receipt, register
    from flextrack.config import config
"""

__version__ = "0.1.0"
