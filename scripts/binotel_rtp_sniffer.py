from __future__ import annotations

import argparse
import audioop
import fcntl
import json
import socket
import struct
import threading
import time
import wave
from collections import deque
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
import sys
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
from scripts.binotel_baresip_ingest_observability import append_timeline_event

SIOCGIFADDR = 0x8915
ETH_P_IP = 0x0800


@dataclass
class RtpSnifferArtifacts:
    interface_name: str
    saved_files: list[Path]


def find_interface_for_ip(target_ip: str) -> str:
    for _, interface_name in socket.if_nameindex():
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            packed_name = struct.pack("256s", interface_name.encode("utf-8")[:15])
            result = fcntl.ioctl(sock.fileno(), SIOCGIFADDR, packed_name)
            candidate_ip = socket.inet_ntoa(result[20:24])
            if candidate_ip == target_ip:
                return interface_name
        except OSError:
            continue
        finally:
            sock.close()
    raise RuntimeError(f"Could not find network interface for local IP {target_ip}")


def parse_udp_payload(frame: bytes) -> tuple[str, str, int, int, bytes] | None:
    if len(frame) < 42:
        return None
    ether_type = struct.unpack("!H", frame[12:14])[0]
    if ether_type != ETH_P_IP:
        return None
    ip_header = frame[14:]
    version_ihl = ip_header[0]
    version = version_ihl >> 4
    if version != 4:
        return None
    ihl = (version_ihl & 0x0F) * 4
    if len(ip_header) < ihl + 8:
        return None
    protocol = ip_header[9]
    if protocol != 17:
        return None
    src_ip = socket.inet_ntoa(ip_header[12:16])
    dst_ip = socket.inet_ntoa(ip_header[16:20])
    udp_offset = 14 + ihl
    udp_header = frame[udp_offset : udp_offset + 8]
    src_port, dst_port, udp_length, _ = struct.unpack("!HHHH", udp_header)
    payload = frame[udp_offset + 8 : udp_offset + udp_length]
    return src_ip, dst_ip, src_port, dst_port, payload


def extract_rtp_pcma_payload(udp_payload: bytes) -> bytes | None:
    if len(udp_payload) < 12:
        return None
    version = udp_payload[0] >> 6
    if version != 2:
        return None
    cc = udp_payload[0] & 0x0F
    has_extension = bool(udp_payload[0] & 0x10)
    payload_type = udp_payload[1] & 0x7F
    if payload_type != 8:
        return None
    header_length = 12 + cc * 4
    if len(udp_payload) < header_length:
        return None
    if has_extension:
        if len(udp_payload) < header_length + 4:
            return None
        extension_length = struct.unpack("!H", udp_payload[header_length + 2 : header_length + 4])[0] * 4
        header_length += 4 + extension_length
        if len(udp_payload) < header_length:
            return None
    return udp_payload[header_length:]


def extract_rtp_pcma_packet(udp_payload: bytes) -> tuple[int, int, bytes] | None:
    if len(udp_payload) < 12:
        return None
    version = udp_payload[0] >> 6
    if version != 2:
        return None
    cc = udp_payload[0] & 0x0F
    has_extension = bool(udp_payload[0] & 0x10)
    payload_type = udp_payload[1] & 0x7F
    if payload_type != 8:
        return None
    sequence = struct.unpack("!H", udp_payload[2:4])[0]
    timestamp = struct.unpack("!I", udp_payload[4:8])[0]
    header_length = 12 + cc * 4
    if len(udp_payload) < header_length:
        return None
    if has_extension:
        if len(udp_payload) < header_length + 4:
            return None
        extension_length = struct.unpack("!H", udp_payload[header_length + 2 : header_length + 4])[0] * 4
        header_length += 4 + extension_length
        if len(udp_payload) < header_length:
            return None
    return sequence, timestamp, udp_payload[header_length:]


def write_wav_file(target_path: Path, pcm_frames: bytes, *, sample_rate: int = 8000) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(target_path), "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(pcm_frames)


class SpeechSegmentWriter:
    def __init__(
        self,
        dumps_dir: Path,
        session_dir: Path | None = None,
        *,
        energy_threshold: int = 250,
        start_frames: int = 2,
        end_silence_frames: int = 7,
        min_voiced_frames: int = 6,
        pre_roll_frames: int = 14,
        sample_rate: int = 8000,
        chain_gap_seconds: float = 0.9,
    ) -> None:
        self.dumps_dir = dumps_dir
        self.session_dir = session_dir
        self.energy_threshold = energy_threshold
        self.start_frames = start_frames
        self.end_silence_frames = end_silence_frames
        self.min_voiced_frames = min_voiced_frames
        self.sample_rate = sample_rate
        self.chain_gap_seconds = chain_gap_seconds
        self.pre_roll: deque[tuple[bytes, dict[str, int | float | None]]] = deque(maxlen=pre_roll_frames)
        self.saved_files: list[Path] = []
        self.sequence = 0
        self.chain_id = 0
        self.chain_chunk_index = 0
        self.last_segment_end_rtp_timestamp: int | None = None
        self.last_segment_end_ts: float | None = None
        self.reset_segment()

    def reset_segment(self) -> None:
        self.current_frames: list[bytes] = []
        self.current_frame_meta: list[dict[str, int | float | None]] = []
        self.voiced_run = 0
        self.silence_run = 0
        self.voiced_frames = 0
        self.in_segment = False

    def _metadata_path(self) -> Path:
        return self.dumps_dir / "rtp-decode-chunks.jsonl"

    def _append_chunk_metadata(self, payload: dict[str, object]) -> None:
        self._metadata_path().parent.mkdir(parents=True, exist_ok=True)
        with self._metadata_path().open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False) + "\n")

    def _maybe_rotate_chain(self, *, segment_start_rtp_timestamp: int | None, segment_start_ts: float | None) -> None:
        if self.chain_id == 0:
            self.chain_id = 1
            self.chain_chunk_index = 0
            return
        if self.last_segment_end_rtp_timestamp is not None and segment_start_rtp_timestamp is not None:
            gap_samples = max(segment_start_rtp_timestamp - self.last_segment_end_rtp_timestamp, 0)
            if gap_samples / float(self.sample_rate) <= self.chain_gap_seconds:
                return
            self.chain_id += 1
            self.chain_chunk_index = 0
            return
        if self.last_segment_end_ts is not None and segment_start_ts is not None:
            if segment_start_ts - self.last_segment_end_ts <= self.chain_gap_seconds:
                return
        self.chain_id += 1
        self.chain_chunk_index = 0

    def _flush_segment(self) -> Path | None:
        if self.voiced_frames < self.min_voiced_frames:
            self.reset_segment()
            return None
        segment_start_meta = self.current_frame_meta[0] if self.current_frame_meta else {}
        segment_end_meta = self.current_frame_meta[-1] if self.current_frame_meta else {}
        for frame, meta in zip(self.current_frames, self.current_frame_meta):
            if audioop.rms(frame, 2) >= self.energy_threshold:
                segment_start_meta = meta
                break
        for frame, meta in zip(reversed(self.current_frames), reversed(self.current_frame_meta)):
            if audioop.rms(frame, 2) >= self.energy_threshold:
                segment_end_meta = meta
                break
        segment_start_ts = segment_start_meta.get("received_at") if isinstance(segment_start_meta, dict) else None
        segment_start_rtp_timestamp = (
            segment_start_meta.get("rtp_timestamp") if isinstance(segment_start_meta, dict) else None
        )
        segment_end_ts = segment_end_meta.get("received_at") if isinstance(segment_end_meta, dict) else None
        segment_end_rtp_timestamp = (
            segment_end_meta.get("rtp_timestamp") if isinstance(segment_end_meta, dict) else None
        )
        self._maybe_rotate_chain(
            segment_start_rtp_timestamp=segment_start_rtp_timestamp if isinstance(segment_start_rtp_timestamp, int) else None,
            segment_start_ts=segment_start_ts if isinstance(segment_start_ts, (float, int)) else None,
        )
        pcm_frames = b"".join(self.current_frames)
        self.sequence += 1
        self.chain_chunk_index += 1
        output_path = self.dumps_dir / f"rtp-{self.sequence:04d}-decode.wav"
        write_wav_file(output_path, pcm_frames, sample_rate=self.sample_rate)
        self.saved_files.append(output_path)
        chunk_payload: dict[str, object] = {
            "dump_name": output_path.name,
            "sequence": self.sequence,
            "chain_id": self.chain_id,
            "chunk_index": self.chain_chunk_index,
            "sample_rate": self.sample_rate,
            "voiced_frames": self.voiced_frames,
            "silence_run_frames": self.silence_run,
            "rtp_sequence_start": segment_start_meta.get("rtp_sequence") if isinstance(segment_start_meta, dict) else None,
            "rtp_sequence_end": segment_end_meta.get("rtp_sequence") if isinstance(segment_end_meta, dict) else None,
            "rtp_timestamp_start": segment_start_rtp_timestamp,
            "rtp_timestamp_end": segment_end_rtp_timestamp,
            "received_at_start": segment_start_ts,
            "received_at_end": segment_end_ts,
        }
        self._append_chunk_metadata(chunk_payload)
        if self.session_dir:
            append_timeline_event(
                self.session_dir,
                "rtp_dump_created",
                dump_name=output_path.name,
                sequence=self.sequence,
                chain_id=self.chain_id,
                chunk_index=self.chain_chunk_index,
            )
            append_timeline_event(
                self.session_dir,
                "rtp_decode_chunk_meta",
                **chunk_payload,
            )
        if isinstance(segment_end_rtp_timestamp, int):
            self.last_segment_end_rtp_timestamp = segment_end_rtp_timestamp
        if isinstance(segment_end_ts, (float, int)):
            self.last_segment_end_ts = float(segment_end_ts)
        self.reset_segment()
        return output_path

    def feed(
        self,
        pcm_frame: bytes,
        *,
        rtp_sequence: int | None = None,
        rtp_timestamp: int | None = None,
        received_at: float | None = None,
    ) -> Path | None:
        rms = audioop.rms(pcm_frame, 2)
        voiced = rms >= self.energy_threshold
        frame_meta: dict[str, int | float | None] = {
            "rtp_sequence": int(rtp_sequence) if isinstance(rtp_sequence, int) else None,
            "rtp_timestamp": int(rtp_timestamp) if isinstance(rtp_timestamp, int) else None,
            "received_at": float(received_at) if isinstance(received_at, (float, int)) else None,
        }
        if not self.in_segment:
            self.pre_roll.append((pcm_frame, frame_meta))
            self.voiced_run = self.voiced_run + 1 if voiced else 0
            if self.voiced_run >= self.start_frames:
                self.in_segment = True
                self.current_frames = [entry[0] for entry in self.pre_roll]
                self.current_frame_meta = [entry[1] for entry in self.pre_roll]
                self.voiced_frames = sum(
                    1 for entry in self.pre_roll if audioop.rms(entry[0], 2) >= self.energy_threshold
                )
                self.silence_run = 0
            return None
        self.current_frames.append(pcm_frame)
        self.current_frame_meta.append(frame_meta)
        if voiced:
            self.voiced_frames += 1
            self.silence_run = 0
        else:
            self.silence_run += 1
        if self.silence_run >= self.end_silence_frames:
            return self._flush_segment()
        return None

    def finalize(self) -> Path | None:
        if not self.in_segment:
            return None
        return self._flush_segment()


def sniff_rtp_to_wav_segments(
    *,
    dumps_dir: Path,
    local_ip: str,
    remote_ip: str | None,
    stop_at: float,
    interface_name: str | None = None,
    stop_event: threading.Event | None = None,
    session_dir: Path | None = None,
) -> RtpSnifferArtifacts:
    resolved_interface = interface_name or find_interface_for_ip(local_ip)
    writer = SpeechSegmentWriter(dumps_dir, session_dir=session_dir)
    sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_IP))
    sock.bind((resolved_interface, 0))
    sock.settimeout(0.5)
    try:
        while time.time() < stop_at:
            if stop_event is not None and stop_event.is_set():
                break
            try:
                frame, _ = sock.recvfrom(65535)
            except socket.timeout:
                continue
            parsed = parse_udp_payload(frame)
            if parsed is None:
                continue
            src_ip, dst_ip, _src_port, dst_port, udp_payload = parsed
            if dst_ip != local_ip or not (10000 <= dst_port <= 20000):
                continue
            if remote_ip and src_ip != remote_ip:
                continue
            packet = extract_rtp_pcma_packet(udp_payload)
            if packet is None:
                continue
            rtp_sequence, rtp_timestamp, payload = packet
            pcm_frame = audioop.alaw2lin(payload, 2)
            try:
                writer.feed(
                    pcm_frame,
                    rtp_sequence=rtp_sequence,
                    rtp_timestamp=rtp_timestamp,
                    received_at=time.time(),
                )
            except TypeError:
                writer.feed(pcm_frame)
        writer.finalize()
    finally:
        sock.close()
    return RtpSnifferArtifacts(interface_name=resolved_interface, saved_files=writer.saved_files)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Sniff incoming RTP/PCMA packets and save speech segments as WAV files.")
    parser.add_argument("--dumps-dir", required=True, help="Directory for generated WAV files.")
    parser.add_argument("--local-ip", required=True, help="Local media IP.")
    parser.add_argument("--remote-ip", default=None, help="Optional remote media IP.")
    parser.add_argument("--run-seconds", type=float, default=30.0, help="How long to sniff for RTP packets.")
    parser.add_argument("--interface", default=None, help="Optional explicit network interface.")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    artifacts = sniff_rtp_to_wav_segments(
        dumps_dir=Path(args.dumps_dir).resolve(),
        local_ip=args.local_ip,
        remote_ip=args.remote_ip,
        stop_at=time.time() + args.run_seconds,
        interface_name=args.interface,
    )
    print(
        {
            "interface_name": artifacts.interface_name,
            "saved_files": [str(path) for path in artifacts.saved_files],
        }
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
