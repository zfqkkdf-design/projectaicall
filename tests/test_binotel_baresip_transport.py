import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.binotel_baresip_transport import (
    build_launch_command,
    render_baresip_account,
    render_baresip_config,
    write_profile,
)


RUNTIME_CONFIG = {
    "line_number": "1000",
    "internal_number": "1000",
    "sip_host": "45.91.130.59",
    "sip_domain": "sip9.binotel.com",
    "sip_port": 5060,
    "sip_username": "6jupwche",
    "password_configured": True,
    "transport": "UDP",
    "codec": "G711A",
    "rtp_port_range": "10000-20000",
}


class BinotelBaresipTransportTests(unittest.TestCase):
    def test_render_baresip_config_contains_runtime_values(self):
        config = render_baresip_config(
            RUNTIME_CONFIG,
            audio_source="alsa,default",
            audio_player="alsa,default",
            ctrl_tcp_listen="127.0.0.1:4444",
        )

        self.assertIn("rtp_ports\t\t10000-20000", config)
        self.assertIn("module\t\t\talsa.so", config)
        self.assertIn("module\t\t\tg711.so", config)
        self.assertIn("ctrl_tcp_listen\t\t127.0.0.1:4444", config)

    def test_render_baresip_account_contains_registration_uri(self):
        account = render_baresip_account(RUNTIME_CONFIG, sip_password="secret123")

        self.assertIn('<sip:6jupwche@sip9.binotel.com:5060;transport=udp>', account)
        self.assertIn("auth_user=6jupwche", account)
        self.assertIn("audio_codecs=pcma", account)
        self.assertIn("answermode=auto", account)

    def test_render_baresip_account_embeds_password_when_provided(self):
        account = render_baresip_account(RUNTIME_CONFIG, sip_password="secret123")

        self.assertIn("auth_pass=secret123", account)

    def test_write_profile_creates_expected_files(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            artifacts = write_profile(
                RUNTIME_CONFIG,
                profile_dir=Path(tmp_dir) / "baresip-profile",
                audio_source="alsa,default",
                audio_player="alsa,default",
                ctrl_tcp_listen="127.0.0.1:4444",
                sip_password="secret123",
            )

            self.assertTrue(artifacts.config_path.exists())
            self.assertTrue(artifacts.accounts_path.exists())
            self.assertTrue(artifacts.contacts_path.exists())
            self.assertTrue(artifacts.metadata_path.exists())
            self.assertEqual(artifacts.launch_command[0].endswith("baresip"), True)
            self.assertIn("auth_pass=secret123", artifacts.accounts_path.read_text(encoding="utf-8"))

    def test_render_baresip_account_uses_env_password_when_not_passed_explicitly(self):
        with patch.dict("os.environ", {"BINOTEL_SIP_PASSWORD": "from-env"}, clear=False):
            account = render_baresip_account(RUNTIME_CONFIG)

        self.assertIn("auth_pass=from-env", account)

    def test_build_launch_command_supports_timeout(self):
        command = build_launch_command(Path("/tmp/profile"), run_seconds=5)

        self.assertIn("-f", command)
        self.assertIn("/tmp/profile", command)
        self.assertIn("-t", command)
        self.assertIn("5", command)


if __name__ == "__main__":
    unittest.main()
