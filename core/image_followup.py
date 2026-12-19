"""Bind a QQ sender's recent images to their next text in the same group."""

from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from astrbot.core.message.components import Image, Reply
from astrbot.core.utils.media_utils import resolve_image_ref_to_base64_data


_MAX_PENDING_SENDERS = 256
_MAX_IMAGES = 4
_LEGACY_MESSAGE_BYTES = 8 * 1024 * 1024
_LEGACY_CACHE_CHARS = 32 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class _ImageMessage:
    received_at: float
    message_id: str
    refs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _Pending:
    expires: float
    messages: tuple[_ImageMessage, ...]


def _sender_key(event, snapshot) -> tuple[str, str, str] | None:
    if (
        snapshot.is_private or not snapshot.group_id or not snapshot.scope
        or not snapshot.self_id or not snapshot.sender_id or not snapshot.message_id
        or snapshot.sender_id == snapshot.self_id or event.get_platform_name() != "aiocqhttp"
    ):
        return None
    return snapshot.scope, snapshot.self_id, snapshot.sender_id


async def _capture_legacy_images(paths: tuple[str, ...]) -> tuple[str, ...]:
    # Older AstrBot preprocessors delete these paths when the image event ends.
    # Retain bounded in-memory payloads without changing that event's cleanup.
    remaining = _LEGACY_MESSAGE_BYTES
    refs = []
    for path in paths:
        try:
            size = Path(path).stat().st_size
            if not 0 < size <= remaining:
                continue
            image = await resolve_image_ref_to_base64_data(path, default_mime_type=None)
        except (OSError, ValueError):
            continue
        if image is not None:
            refs.append(image.to_data_url())
            remaining -= size
    return tuple(refs)


class ImageFollowup:
    def __init__(self) -> None:
        self._pending: dict[tuple[str, str, str], _Pending] = {}
        self._closed = False

    def close(self) -> None:
        self._closed = True
        self._pending.clear()

    def _expire(self, now: float) -> None:
        for key in [k for k, item in self._pending.items() if item.expires <= now]:
            self._pending.pop(key)

    async def remember_media(self, event, snapshot, *, window: float) -> None:
        key = _sender_key(event, snapshot)
        if self._closed or key is None:
            return
        parts = event.get_messages()
        if event.is_at_or_wake_command or any(isinstance(part, Reply) for part in parts):
            self.take(event, snapshot, window=window)
            return
        # Use only successful PreProcessStage outputs; do not fetch URLs again.
        refs = tuple(dict.fromkeys(
            part.path for part in parts
            if isinstance(part, Image) and part.path and part.path == part.file == part.url
            and Path(part.path).is_absolute()
        ))[:_MAX_IMAGES]
        if not refs:
            return
        # Current AstrBot leaves normalized image attachments available after
        # the source event. Legacy versions need the snapshot above instead.
        legacy = not callable(getattr(event, "untrack_temporary_local_file", None))
        if legacy:
            refs = await _capture_legacy_images(refs)
        if not refs or self._closed:
            return
        now = monotonic()
        self._expire(now)
        received_at = event.created_at
        pending = self._pending.get(key)
        messages = pending.messages if pending else ()
        if any(m.message_id == snapshot.message_id for m in messages):
            return
        messages = tuple(sorted(
            (*messages, _ImageMessage(received_at, snapshot.message_id, refs)),
            key=lambda m: m.received_at,
        ))
        recent = tuple(m for m in messages if messages[-1].received_at - m.received_at <= window)
        self._pending.pop(key, None)
        self._pending[key] = _Pending(now + window, recent[-_MAX_IMAGES:])
        while len(self._pending) > _MAX_PENDING_SENDERS or (
            legacy and sum(len(ref) for item in self._pending.values()
                           for m in item.messages for ref in m.refs) > _LEGACY_CACHE_CHARS
        ):
            self._pending.pop(next(iter(self._pending)))

    def take(self, event, snapshot, *, window: float) -> tuple[str, ...]:
        key = _sender_key(event, snapshot)
        if self._closed or key is None:
            return ()
        self._expire(monotonic())
        pending = self._pending.pop(key, None)
        if not pending:
            return ()
        # The adapter timestamp is rounded to seconds; use the event's receive
        # time so a photo that arrived after the text is never attached to it.
        received_at = event.created_at
        later = tuple(m for m in pending.messages if m.received_at > received_at)
        if later:
            self._pending[key] = _Pending(pending.expires, later)
        return tuple(dict.fromkeys(
            ref for m in pending.messages if 0 <= received_at - m.received_at <= window
            for ref in m.refs
        ))[-_MAX_IMAGES:]

    def for_turn(self, event, snapshot, batch, *, window: float) -> tuple[str, ...]:
        bound = tuple(
            ref for item in batch
            if item.followup_images and item.snapshot.sender_id == snapshot.sender_id
            and item.snapshot.self_id == snapshot.self_id and item.event.created_at <= event.created_at
            for ref in item.followup_images
        )
        # While this text was batching, preprocessing of an earlier photo may
        # have finished. Match against the owner's original event, not now.
        return tuple(dict.fromkeys((*bound, *self.take(event, snapshot, window=window))))[-_MAX_IMAGES:]
