"""Shared gRPC contract for every Email Forensics service.

The single source of truth is ``contracts/email_forensics.proto``. Regenerate
the files under ``generated/`` with ``./scripts/generate_contracts.sh`` after
editing the proto file.
"""

from .generated import email_forensics_pb2 as pb
from .generated import email_forensics_pb2_grpc as pb_grpc

__all__ = ["pb", "pb_grpc"]
