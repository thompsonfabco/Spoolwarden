"""Stage 3 native gateway package (listener, parser, status stream, commands, media relay, qualification)."""
from __future__ import annotations

from .commands import dispatch_gateway_command, validate_command_payload
from .listener import SessionRegistry, dispatch_native_request, handle_native, handle_submit
from .media_relay import issue_ticket_for_endpoint, relay_camera_frames, verify_ticket
from .parser import ParserRejection, parse_json_rpc, parse_json_strict, parse_profile_request
from .qualification import (
    gateway_qualification_command,
    handle_unsupported_profile,
    validate_qualification_record,
)
from .status_stream import format_protocol_frame, stream_status_frames

__all__ = [
    "ParserRejection",
    "SessionRegistry",
    "dispatch_gateway_command",
    "dispatch_native_request",
    "format_protocol_frame",
    "gateway_qualification_command",
    "handle_native",
    "handle_submit",
    "handle_unsupported_profile",
    "issue_ticket_for_endpoint",
    "parse_json_rpc",
    "parse_json_strict",
    "parse_profile_request",
    "relay_camera_frames",
    "stream_status_frames",
    "validate_command_payload",
    "validate_qualification_record",
    "verify_ticket",
]
