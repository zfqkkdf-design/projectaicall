import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

import app.main as main_module


class AudioTranscribeEndpointTests(unittest.TestCase):
    def test_transcribe_audio_dispatches_to_elevenlabs_realtime_provider(self):
        mock_result = type(
            "MockResult",
            (),
            {
                "transcript": "Так, актуально",
                "raw_transcript": "Так, актуально",
                "detected_language": "uk",
                "first_partial_latency_ms": 120.0,
                "first_committed_latency_ms": 220.0,
                "final_transcript_latency_ms": 260.0,
            },
        )()

        with TestClient(main_module.app) as client, patch.object(
            main_module.elevenlabs_realtime_stt_service,
            "transcribe",
            new=AsyncMock(return_value=mock_result),
        ) as elevenlabs_transcribe, patch.object(
            main_module.deepgram_service,
            "transcribe",
            new=AsyncMock(side_effect=AssertionError("deepgram should not be called")),
        ):
            response = client.post(
                "/api/audio/transcribe",
                data={"language": "uk", "provider": "elevenlabs_realtime", "stage_hint": "order_confirmation"},
                files={"audio_file": ("test.wav", b"RIFF" + (b"\x00" * 2048), "audio/wav")},
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["provider"], "elevenlabs_realtime")
        self.assertEqual(payload["transcript"], "Так, актуально.")
        self.assertEqual(payload["first_partial_latency_ms"], 120.0)
        self.assertEqual(payload["first_committed_latency_ms"], 220.0)
        self.assertEqual(payload["final_transcript_latency_ms"], 260.0)
        elevenlabs_transcribe.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
