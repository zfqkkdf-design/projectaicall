import json
import tempfile
import unittest
from pathlib import Path

from scripts.binotel_rtp_sniffer import SpeechSegmentWriter


def _pcm_frame(*, samples: int, amplitude: int) -> bytes:
    value = int(amplitude).to_bytes(2, byteorder="little", signed=True)
    return value * int(samples)


class BinotelRtpSnifferSegmentationTests(unittest.TestCase):
    def test_decode_segments_form_chain_for_split_utterance(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            dumps_dir = Path(tmp_dir)
            writer = SpeechSegmentWriter(
                dumps_dir,
                session_dir=None,
                energy_threshold=50,
                start_frames=2,
                end_silence_frames=7,
                min_voiced_frames=6,
                pre_roll_frames=2,
                sample_rate=8000,
                chain_gap_seconds=0.9,
            )

            samples_per_frame = 160
            silence = _pcm_frame(samples=samples_per_frame, amplitude=0)
            voiced = _pcm_frame(samples=samples_per_frame, amplitude=500)
            rtp_ts = 1_000_000
            rtp_seq = 10_000

            for _ in range(12):
                writer.feed(silence, rtp_sequence=rtp_seq, rtp_timestamp=rtp_ts, received_at=0.0)
                rtp_seq += 1
                rtp_ts += samples_per_frame

            for _ in range(20):
                writer.feed(voiced, rtp_sequence=rtp_seq, rtp_timestamp=rtp_ts, received_at=0.0)
                rtp_seq += 1
                rtp_ts += samples_per_frame

            for _ in range(10):
                writer.feed(silence, rtp_sequence=rtp_seq, rtp_timestamp=rtp_ts, received_at=0.0)
                rtp_seq += 1
                rtp_ts += samples_per_frame

            for _ in range(20):
                writer.feed(voiced, rtp_sequence=rtp_seq, rtp_timestamp=rtp_ts, received_at=0.0)
                rtp_seq += 1
                rtp_ts += samples_per_frame

            for _ in range(7):
                writer.feed(silence, rtp_sequence=rtp_seq, rtp_timestamp=rtp_ts, received_at=0.0)
                rtp_seq += 1
                rtp_ts += samples_per_frame

            writer.finalize()

            self.assertEqual(len(writer.saved_files), 2)
            metadata_path = dumps_dir / "rtp-decode-chunks.jsonl"
            self.assertTrue(metadata_path.exists())
            chunks = [json.loads(line) for line in metadata_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            self.assertEqual(len(chunks), 2)
            self.assertEqual(chunks[0]["chain_id"], chunks[1]["chain_id"])
            self.assertEqual(chunks[0]["chunk_index"], 1)
            self.assertEqual(chunks[1]["chunk_index"], 2)
            self.assertEqual(chunks[0]["dump_name"], "rtp-0001-decode.wav")
            self.assertEqual(chunks[1]["dump_name"], "rtp-0002-decode.wav")
            self.assertIsInstance(chunks[0]["rtp_timestamp_start"], int)
            self.assertIsInstance(chunks[0]["rtp_timestamp_end"], int)
            self.assertGreater(chunks[0]["rtp_timestamp_end"], chunks[0]["rtp_timestamp_start"])

    def test_chain_rotates_for_long_gap(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            dumps_dir = Path(tmp_dir)
            writer = SpeechSegmentWriter(
                dumps_dir,
                session_dir=None,
                energy_threshold=50,
                start_frames=2,
                end_silence_frames=7,
                min_voiced_frames=6,
                pre_roll_frames=2,
                sample_rate=8000,
                chain_gap_seconds=0.5,
            )

            samples_per_frame = 160
            silence = _pcm_frame(samples=samples_per_frame, amplitude=0)
            voiced = _pcm_frame(samples=samples_per_frame, amplitude=500)
            rtp_ts = 2_000_000
            rtp_seq = 20_000

            for _ in range(10):
                writer.feed(voiced, rtp_sequence=rtp_seq, rtp_timestamp=rtp_ts, received_at=0.0)
                rtp_seq += 1
                rtp_ts += samples_per_frame

            for _ in range(7):
                writer.feed(silence, rtp_sequence=rtp_seq, rtp_timestamp=rtp_ts, received_at=0.0)
                rtp_seq += 1
                rtp_ts += samples_per_frame

            gap_frames = int((writer.chain_gap_seconds + 0.6) * writer.sample_rate / samples_per_frame)
            for _ in range(gap_frames):
                writer.feed(silence, rtp_sequence=rtp_seq, rtp_timestamp=rtp_ts, received_at=0.0)
                rtp_seq += 1
                rtp_ts += samples_per_frame

            for _ in range(10):
                writer.feed(voiced, rtp_sequence=rtp_seq, rtp_timestamp=rtp_ts, received_at=0.0)
                rtp_seq += 1
                rtp_ts += samples_per_frame

            for _ in range(7):
                writer.feed(silence, rtp_sequence=rtp_seq, rtp_timestamp=rtp_ts, received_at=0.0)
                rtp_seq += 1
                rtp_ts += samples_per_frame

            writer.finalize()

            chunks = [
                json.loads(line)
                for line in (dumps_dir / "rtp-decode-chunks.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(len(chunks), 2)
            self.assertNotEqual(chunks[0]["chain_id"], chunks[1]["chain_id"])


if __name__ == "__main__":
    unittest.main()
