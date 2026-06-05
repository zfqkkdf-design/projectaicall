import socket
import struct
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.binotel_rtp_sniffer import ETH_P_IP, extract_rtp_pcma_payload, sniff_rtp_to_wav_segments


def _build_rtp_frame(*, src_ip: str, dst_ip: str, dst_port: int, payload_type: int = 8, payload: bytes = b"\xd5") -> bytes:
    ethernet_header = b"\x00" * 12 + struct.pack("!H", ETH_P_IP)
    rtp_header = bytes([0x80, payload_type & 0x7F]) + b"\x00\x01\x00\x00\x00\x01\x00\x00\x00\x01"
    udp_payload = rtp_header + payload
    udp_length = 8 + len(udp_payload)
    udp_header = struct.pack("!HHHH", 16000, dst_port, udp_length, 0)
    total_length = 20 + udp_length
    ip_header = struct.pack(
        "!BBHHHBBH4s4s",
        0x45,
        0,
        total_length,
        0,
        0,
        64,
        17,
        0,
        socket.inet_aton(src_ip),
        socket.inet_aton(dst_ip),
    )
    return ethernet_header + ip_header + udp_header + udp_payload


class _FakeSpeechSegmentWriter:
    def __init__(self, dumps_dir: Path, **kwargs) -> None:
        self.dumps_dir = dumps_dir
        self.saved_files: list[Path] = []

    def feed(self, pcm_frame: bytes) -> Path | None:
        output_path = self.dumps_dir / "rtp-0001-decode.wav"
        output_path.write_bytes(pcm_frame)
        self.saved_files = [output_path]
        return output_path

    def finalize(self) -> Path | None:
        return None


class _FakeRawSocket:
    def __init__(self, *args, **kwargs) -> None:
        self.frames = [
            _build_rtp_frame(src_ip="198.51.100.7", dst_ip="203.0.113.10", dst_port=15000),
        ]

    def bind(self, address) -> None:
        self.address = address

    def settimeout(self, value: float) -> None:
        self.timeout = value

    def recvfrom(self, size: int):
        if self.frames:
            return self.frames.pop(0), ("ignored", 0)
        raise socket.timeout()

    def close(self) -> None:
        return None


class BinotelRtpSnifferTests(unittest.TestCase):
    def test_extract_rtp_pcma_payload_returns_payload(self):
        payload = extract_rtp_pcma_payload(b"\x80\x08\x00\x01\x00\x00\x00\x01\x00\x00\x00\x01\xaa\xbb")
        self.assertEqual(payload, b"\xaa\xbb")

    def test_sniffer_accepts_any_source_ip_when_remote_ip_is_not_set(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            dumps_dir = Path(tmp_dir)
            time_values = iter([0.0, 0.1, 1.1])

            with patch("scripts.binotel_rtp_sniffer.socket.socket", return_value=_FakeRawSocket()), patch(
                "scripts.binotel_rtp_sniffer.SpeechSegmentWriter", _FakeSpeechSegmentWriter
            ), patch("scripts.binotel_rtp_sniffer.time.time", side_effect=lambda: next(time_values)):
                artifacts = sniff_rtp_to_wav_segments(
                    dumps_dir=dumps_dir,
                    local_ip="203.0.113.10",
                    remote_ip=None,
                    stop_at=1.0,
                    interface_name="eth0",
                )

        self.assertEqual(artifacts.interface_name, "eth0")
        self.assertEqual(artifacts.saved_files, [dumps_dir / "rtp-0001-decode.wav"])

    def test_sniffer_stops_when_stop_event_is_set(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            dumps_dir = Path(tmp_dir)
            stop_event = threading.Event()
            stop_event.set()

            with patch("scripts.binotel_rtp_sniffer.socket.socket", return_value=_FakeRawSocket()), patch(
                "scripts.binotel_rtp_sniffer.SpeechSegmentWriter", _FakeSpeechSegmentWriter
            ):
                artifacts = sniff_rtp_to_wav_segments(
                    dumps_dir=dumps_dir,
                    local_ip="203.0.113.10",
                    remote_ip=None,
                    stop_at=10.0,
                    interface_name="eth0",
                    stop_event=stop_event,
                )

        self.assertEqual(artifacts.interface_name, "eth0")
        self.assertEqual(artifacts.saved_files, [])


if __name__ == "__main__":
    unittest.main()
