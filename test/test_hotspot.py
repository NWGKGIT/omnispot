"""Tests for the hotspot.py backend and omnispot-helper validation.

No root, Wi-Fi hardware, or running Omarchy shell needed. System commands
are mocked with unittest.mock so every test runs in an isolated tmpdir.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import hotspot

# ---------------------------------------------------------------------------
# Subnet selection
# ---------------------------------------------------------------------------

class TestSubnetSelection:
    def test_default_when_no_conflicts(self):
        with patch("hotspot.get_routes", return_value=[]):
            assert hotspot.pick_subnet() == "10.42.0.0/24"

    def test_skips_first_when_in_use(self):
        routes = [{"dst": "10.42.0.0/24"}]
        with patch("hotspot.get_routes", return_value=routes):
            assert hotspot.pick_subnet() == "10.42.1.0/24"

    def test_skips_multiple_conflicts(self):
        routes = [
            {"dst": "10.42.0.0/24"},
            {"dst": "10.42.1.0/24"},
            {"dst": "10.42.2.0/24"},
            {"dst": "10.43.0.0/24"},
        ]
        with patch("hotspot.get_routes", return_value=routes):
            assert hotspot.pick_subnet() == "10.42.99.0/24"

    def test_ignores_default_route(self):
        routes = [{"dst": "default"}, {"dst": "10.42.0.0/24"}]
        with patch("hotspot.get_routes", return_value=routes):
            assert hotspot.pick_subnet() == "10.42.1.0/24"

    def test_handles_empty_routes(self):
        with patch("hotspot.get_routes", return_value=[]):
            assert hotspot.pick_subnet() == "10.42.0.0/24"

    def test_handles_malformed_routes(self):
        routes = [{"dst": "not-a-network"}, {}]
        with patch("hotspot.get_routes", return_value=routes):
            assert hotspot.pick_subnet() == "10.42.0.0/24"


class TestSubnetHelpers:
    def test_gateway(self):
        assert hotspot.subnet_gateway("10.42.0.0/24") == "10.42.0.1"
        assert hotspot.subnet_gateway("10.42.1.0/24") == "10.42.1.1"

    def test_prefix(self):
        assert hotspot.subnet_prefix("10.42.0.0/24") == "10.42.0"
        assert hotspot.subnet_prefix("192.168.12.0/24") == "192.168.12"


# ---------------------------------------------------------------------------
# Settings validation
# ---------------------------------------------------------------------------

class TestValidation:
    def test_valid_ssid(self):
        assert hotspot.valid_ssid("a") is True
        assert hotspot.valid_ssid("My Network") is True
        assert hotspot.valid_ssid("a" * 32) is True
        assert hotspot.valid_ssid("Café Net") is True

    def test_invalid_ssid(self):
        assert hotspot.valid_ssid("") is False
        # 33 ASCII chars = 33 bytes > 32
        assert hotspot.valid_ssid("a" * 33) is False
        assert hotspot.valid_ssid("line\nbreak") is False
        assert hotspot.valid_ssid("carriage\rreturn") is False
        assert hotspot.valid_ssid("nul\x00byte") is False
        assert hotspot.valid_ssid("del\x7fchar") is False
        assert hotspot.valid_ssid(123) is False  # type: ignore[arg-type]

    def test_valid_password(self):
        assert hotspot.valid_pass("12345678") is True
        assert hotspot.valid_pass("a" * 63) is True
        assert hotspot.valid_pass("hunter2!@#$%") is True

    def test_invalid_password(self):
        assert hotspot.valid_pass("short") is False
        assert hotspot.valid_pass("a" * 64) is False
        assert hotspot.valid_pass("") is False
        assert hotspot.valid_pass("nonasciié123") is False
        assert hotspot.valid_pass("tab\tpassword") is False
        assert hotspot.valid_pass(12345678) is False  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Settings persistence
# ---------------------------------------------------------------------------

class TestSettings:
    def test_creates_on_first_run(self, isolated_env):
        settings = hotspot.ensure_settings()
        assert len(settings["password"]) == 12
        assert settings["band"] == "any"
        assert settings["ssid"].endswith("hotspot")

        # Verify file and directory permissions (owner-only).
        mode = oct(isolated_env["settings"].stat().st_mode)[-3:]
        dir_mode = oct(isolated_env["config_dir"].stat().st_mode)[-3:]
        assert mode == "600"
        assert dir_mode == "700"

    def test_tightens_existing_loose_permissions(self, isolated_env):
        isolated_env["settings"].write_text('{"ssid":"Old","password":"oldpassword","band":"any"}')
        os.chmod(isolated_env["settings"], 0o644)
        hotspot.write_settings("TightNet", "tightpass123", "5")
        mode = oct(isolated_env["settings"].stat().st_mode)[-3:]
        assert mode == "600"

    def test_repairs_invalid_settings_on_ensure(self, isolated_env):
        isolated_env["settings"].write_text(json.dumps({
            "ssid": "Bad\nSSID",
            "password": "short",
            "band": "invalid",
        }))
        settings = hotspot.ensure_settings()
        assert hotspot.valid_ssid(settings["ssid"])
        assert hotspot.valid_pass(settings["password"])
        assert settings["band"] == "any"

    def test_reads_existing(self, isolated_env, write_settings):
        write_settings(ssid="Existing", password="mypass12345", band="5")
        settings = hotspot.ensure_settings()
        assert settings["ssid"] == "Existing"
        assert settings["password"] == "mypass12345"
        assert settings["band"] == "5"

    def test_writes_and_reads_roundtrip(self, isolated_env):
        hotspot.write_settings("Round Trip", "roundtrippass", "2.4")
        settings = hotspot.read_settings()
        assert settings == {"ssid": "Round Trip", "password": "roundtrippass", "band": "2.4"}

    def test_invalid_json_returns_empty(self, isolated_env):
        isolated_env["settings"].write_text("not json")
        settings = hotspot.read_settings()
        assert settings == {}

    def test_missing_file_returns_empty(self, isolated_env):
        isolated_env["settings"].unlink(missing_ok=True)
        settings = hotspot.read_settings()
        assert settings == {}


# ---------------------------------------------------------------------------
# NetworkManager parsing (including escaped colons)
# ---------------------------------------------------------------------------

class TestNmcliParsing:
    def test_split_nmcli_escaped_colons(self):
        assert hotspot._split_nmcli(r"Home\:5G:802-11-wireless:wlo1") == [
            "Home:5G", "802-11-wireless", "wlo1",
        ]
        assert hotspot._split_nmcli(r"A\\B\:C:wifi") == [r"A\B:C", "wifi"]

    def test_uplink_name_handles_escaped_colons_and_skips_ap(self):
        out = (
            "Hotspot:802-11-wireless:ap0\n"
            r"Office\:5G:802-11-wireless:wlo1" + "\n"
        )
        with patch("hotspot.run_quiet", return_value=MagicMock(stdout=out, returncode=0)):
            assert hotspot.uplink_name() == "Office:5G"

    def test_station_connection_unescapes_colons(self):
        out = (
            "GENERAL.STATE:100 (connected)\n"
            r"GENERAL.CONNECTION:Home\:5G" + "\n"
        )
        with patch("hotspot.run_quiet", return_value=MagicMock(stdout=out, returncode=0)):
            assert hotspot.station_connection("wlo1") == "Home:5G"


# ---------------------------------------------------------------------------
# JSON output helpers
# ---------------------------------------------------------------------------

class TestJsonOutput:
    def test_ok_with_data(self):
        result = json.loads(hotspot.json_ok({"foo": "bar"}))
        assert result["ok"] is True
        assert result["data"]["foo"] == "bar"

    def test_ok_without_data(self):
        result = json.loads(hotspot.json_ok())
        assert result["ok"] is True
        assert "data" not in result

    def test_error(self):
        result = json.loads(hotspot.json_error("something broke"))
        assert result["ok"] is False
        assert result["error"] == "something broke"


# ---------------------------------------------------------------------------
# Process management
# ---------------------------------------------------------------------------

class TestProcessManagement:
    def test_is_active_with_hostapd_pid(self, isolated_env):
        pidfile = isolated_env["run_dir"] / "hostapd.pid"
        pidfile.write_text(str(os.getpid()))
        with patch.object(Path, "read_text", side_effect=[str(os.getpid()), "hostapd\n"]):
            assert hotspot.is_active() is True

    def test_is_active_rejects_recycled_non_hostapd_pid(self, isolated_env):
        pidfile = isolated_env["run_dir"] / "hostapd.pid"
        pidfile.write_text(str(os.getpid()))
        # Our own process comm is python/pytest, not hostapd.
        assert hotspot.is_active() is False

    def test_is_active_with_stale_pid(self, isolated_env):
        pidfile = isolated_env["run_dir"] / "hostapd.pid"
        pidfile.write_text("999999999")
        assert hotspot.is_active() is False

    def test_is_active_rejects_non_positive_pid(self, isolated_env):
        pidfile = isolated_env["run_dir"] / "hostapd.pid"
        pidfile.write_text("-1")
        assert hotspot.is_active() is False

    def test_is_active_no_pidfile(self, isolated_env):
        assert hotspot.is_active() is False

    def test_stop_process_missing_pidfile(self, isolated_env):
        # Should not raise.
        hotspot.stop_process(isolated_env["run_dir"] / "nonexistent.pid")

    def test_stop_process_stale_pid(self, isolated_env):
        pidfile = isolated_env["run_dir"] / "test.pid"
        pidfile.write_text("999999999")
        hotspot.stop_process(pidfile)
        assert not pidfile.exists()


# ---------------------------------------------------------------------------
# Helper detection & polkit rule
# ---------------------------------------------------------------------------

class TestHelperDetection:
    def test_not_installed(self, isolated_env):
        assert hotspot.helper_installed() is False

    def test_installed_and_matches(self, isolated_env):
        bundled = hotspot.HERE / "omnispot-helper"
        if bundled.exists():
            isolated_env["helper"].write_bytes(bundled.read_bytes())
            os.chmod(isolated_env["helper"], 0o755)
            with patch("shutil.which", return_value="/usr/bin/hostapd"):
                assert hotspot.helper_installed() is True

    def test_rejects_world_writable_helper(self, isolated_env):
        bundled = hotspot.HERE / "omnispot-helper"
        isolated_env["helper"].write_bytes(bundled.read_bytes())
        os.chmod(isolated_env["helper"], 0o777)
        with patch("shutil.which", return_value="/usr/bin/hostapd"):
            assert hotspot.helper_installed() is False

    def test_rejects_symlink_helper(self, isolated_env):
        bundled = hotspot.HERE / "omnispot-helper"
        isolated_env["helper"].symlink_to(bundled)
        with patch("shutil.which", return_value="/usr/bin/hostapd"):
            assert hotspot.helper_installed() is False

    def test_installed_but_different(self, isolated_env):
        bundled = hotspot.HERE / "omnispot-helper"
        if bundled.exists():
            isolated_env["helper"].write_text("# modified version\n")
            with patch("shutil.which", return_value="/usr/bin/hostapd"):
                assert hotspot.helper_installed() is False

    def test_installed_but_no_hostapd(self, isolated_env):
        bundled = hotspot.HERE / "omnispot-helper"
        if bundled.exists():
            isolated_env["helper"].write_bytes(bundled.read_bytes())
            with patch("shutil.which", return_value=None):
                assert hotspot.helper_installed() is False

    def test_polkit_rule_requires_admin_group(self):
        rule = hotspot.polkit_rule_content(Path("/usr/local/bin/omnispot-helper"))
        assert 'subject.isInGroup("wheel")' in rule
        assert 'subject.isInGroup("sudo")' in rule
        assert 'action.lookup("program") == "/usr/local/bin/omnispot-helper"' in rule


# ---------------------------------------------------------------------------
# Band preference
# ---------------------------------------------------------------------------

class TestBandPref:
    def test_valid_bands(self):
        assert hotspot.band_pref({"band": "2.4"}) == "2.4"
        assert hotspot.band_pref({"band": "5"}) == "5"
        assert hotspot.band_pref({"band": "any"}) == "any"

    def test_invalid_defaults_to_any(self):
        assert hotspot.band_pref({"band": "bogus"}) == "any"
        assert hotspot.band_pref({}) == "any"


# ---------------------------------------------------------------------------
# Client enumeration
# ---------------------------------------------------------------------------

class TestClients:
    def test_empty_when_no_stations(self, isolated_env):
        with patch("hotspot.run_quiet") as mock_run:
            mock_run.return_value = MagicMock(stdout="", returncode=0)
            assert hotspot.list_clients() == []

    def test_parses_stations_with_leases(self, isolated_env):
        station_output = (
            "Station aa:bb:cc:dd:ee:01 (on ap0)\n"
            "  some info\n"
            "Station aa:bb:cc:dd:ee:02 (on ap0)\n"
        )
        with patch("hotspot.run_quiet") as mock_run:
            mock_run.return_value = MagicMock(stdout=station_output, returncode=0)
            lease_file = isolated_env["run_dir"] / "leases"
            lease_file.write_text(
                "1 aa:bb:cc:dd:ee:01 10.42.0.20 pixel *\n"
                "1 aa:bb:cc:dd:ee:02 10.42.0.21 * *\n"
            )
            clients = hotspot.list_clients()
            assert len(clients) == 2
            assert clients[0] == {"mac": "aa:bb:cc:dd:ee:01", "ip": "10.42.0.20", "name": "pixel"}
            assert clients[1] == {"mac": "aa:bb:cc:dd:ee:02", "ip": "10.42.0.21", "name": ""}


# ---------------------------------------------------------------------------
# Random password generation
# ---------------------------------------------------------------------------

class TestRandomPassword:
    def test_length(self):
        pw = hotspot.random_password()
        assert len(pw) == 12

    def test_custom_length(self):
        pw = hotspot.random_password(length=20)
        assert len(pw) == 20

    def test_is_valid(self):
        for _ in range(50):
            pw = hotspot.random_password()
            assert hotspot.valid_pass(pw)

    def test_no_ambiguous_chars(self):
        # The safe charset excludes 0, O, l, I, 1 to avoid confusion.
        for _ in range(100):
            pw = hotspot.random_password()
            for ch in "0OlI1":
                assert ch not in pw

    def test_cmd_genpass_outputs_valid_password(self):
        with patch("hotspot.respond_ok", side_effect=SystemExit(0)) as mock_ok:
            try:
                hotspot.cmd_genpass()
            except SystemExit:
                pass
            mock_ok.assert_called_once()
            pw = mock_ok.call_args[0][0]["password"]
            assert len(pw) == 12
            assert hotspot.valid_pass(pw)


# ---------------------------------------------------------------------------
# Regulatory country and 5 GHz channel selection
# ---------------------------------------------------------------------------

class TestChannels:
    OUT = (
        "Band 2:\n"
        "\t* 5180 MHz [36]\n"
        "\t  No IR\n"
        "\t* 5745 MHz [149]\n"
        "\t  Maximum TX power: 22.0 dBm\n"
        "Band 4:\n"
        "\t* 5955 MHz [1]\n"
    )

    def _pick(self, out):
        with patch("hotspot.phy_of", return_value="phy0"), patch("hotspot.run_quiet") as m:
            m.return_value = MagicMock(returncode=0, stdout=out)
            return hotspot.pick_5ghz_channel("wlo1")

    def test_picks_unrestricted(self):
        assert self._pick(self.OUT) == "149"

    def test_ignores_6ghz(self):
        assert self._pick("\t* 5955 MHz [1]\n") == ""

    def test_none_when_all_restricted(self):
        assert self._pick("\t* 5180 MHz [36]\n\t  No IR\n") == ""

    def test_none_without_phy(self):
        with patch("hotspot.phy_of", return_value=""):
            assert hotspot.pick_5ghz_channel("wlo1") == ""


# ---------------------------------------------------------------------------
# Command logic: cmd_set and cmd_start
# ---------------------------------------------------------------------------

class TestCommandLogic:
    def test_cmd_set_match_preserves_band(self, isolated_env, write_settings):
        write_settings(ssid="OldNet", password="oldpassword", band="5")
        with patch("hotspot.is_active", return_value=False), patch("sys.exit") as mock_exit:
            hotspot.cmd_set(["NewNet", "newpassword123", "match"])
            mock_exit.assert_called_with(0)
        s = hotspot.read_settings()
        assert s["ssid"] == "NewNet"
        assert s["band"] == "5"

    def test_cmd_start_translates_channel_error(self, isolated_env):
        with patch("hotspot.helper_installed", return_value=True), \
             patch("hotspot.wifi_radio_on", return_value=True), \
             patch("hotspot.wifi_device", return_value="wlo1"), \
             patch("hotspot.station_connection", return_value=""), \
             patch("subprocess.run") as mock_sub:
            mock_sub.return_value = MagicMock(
                returncode=1,
                stderr="hostapd: ap0: IEEE 802.11 Hardware does not support configured channel\n",
            )
            with patch("hotspot.respond_error", side_effect=SystemExit(1)) as mock_err:
                try:
                    hotspot.cmd_start()
                except SystemExit:
                    pass
                mock_err.assert_called_once()
                err_msg = mock_err.call_args[0][0]
                assert "regulatory restriction" in err_msg


class TestStartGuards:
    def _start(self, **extra):
        patches = {"hotspot.helper_installed": True, "hotspot.wifi_device": "wlo1"}
        patches.update(extra)
        with patch("hotspot.respond_error", side_effect=SystemExit(1)) as err:
            from contextlib import ExitStack
            with ExitStack() as st:
                for k, v in patches.items():
                    st.enter_context(patch(k, return_value=v))
                try:
                    hotspot.cmd_start()
                except SystemExit:
                    pass
            return err.call_args[0][0]

    def test_radio_off(self, isolated_env):
        assert "turned off" in self._start(**{"hotspot.wifi_radio_on": False})

    def test_no_5ghz_channel(self, isolated_env, write_settings):
        write_settings(band="5")
        msg = self._start(**{"hotspot.wifi_radio_on": True, "hotspot.station_connection": "", "hotspot.pick_5ghz_channel": ""})
        assert "5 GHz" in msg


class TestSetViaEnvironment:
    def test_env_secrets(self, isolated_env, monkeypatch):
        monkeypatch.setenv("OMNISPOT_SSID", "EnvNet")
        monkeypatch.setenv("OMNISPOT_PASS", "envpassword1")
        with patch("hotspot.is_active", return_value=False), patch("sys.exit"):
            hotspot.cmd_set(["2.4"])
        s = hotspot.read_settings()
        assert (s["ssid"], s["password"], s["band"]) == ("EnvNet", "envpassword1", "2.4")


# ---------------------------------------------------------------------------
# omnispot-helper bash validation tests
# ---------------------------------------------------------------------------

class TestHelperValidation:
    HELPER_PATH = Path(__file__).resolve().parent.parent / "omnispot-helper"

    def _validate(self, dev: str, ssid: str, password: str, mode: str, chan: str, subnet: str):
        # Load functions from omnispot-helper without executing its trailing `case`.
        script = "\n".join(self.HELPER_PATH.read_text().splitlines()[:-5])
        runner = (
            f"{script}\n"
            'validate_inputs "$1" "$2" "$3" "$4" "$5" "$6"\n'
        )
        return subprocess.run(
            ["bash", "-c", runner, "_", dev, ssid, password, mode, chan, subnet],
            check=False,
            capture_output=True,
            text=True,
        )

    def test_accepts_valid_inputs_including_utf8_ssid(self):
        res = self._validate("wlo1", "Café Net", "validpass123!", "g", "6", "10.42.0.0/24")
        assert res.returncode == 0, res.stderr

    def test_accepts_5ghz_channel(self):
        res = self._validate("wl-usb_0", "MyAP", "validpass123!", "a", "149", "10.43.0.0/24")
        assert res.returncode == 0, res.stderr

    def test_rejects_arbitrary_subnet(self):
        for bad_net in ("192.168.1.0/24", "8.8.8.0/24", "1/2.3.4.0/24", "10.0.0.0/24"):
            res = self._validate("wlo1", "MyAP", "validpass123!", "g", "6", bad_net)
            assert res.returncode != 0, f"Should reject {bad_net}"

    def test_rejects_invalid_device(self):
        for bad_dev in ("-wlo1", "../eth0", "wlo1;id", ""):
            res = self._validate(bad_dev, "MyAP", "validpass123!", "g", "6", "10.42.0.0/24")
            assert res.returncode != 0, f"Should reject {bad_dev}"

    def test_rejects_out_of_range_channel(self):
        for mode, bad_ch in (("g", "0"), ("g", "06"), ("g", "36"), ("a", "6"), ("a", "999")):
            res = self._validate("wlo1", "MyAP", "validpass123!", mode, bad_ch, "10.42.0.0/24")
            assert res.returncode != 0, f"Should reject {mode}/{bad_ch}"

    def test_rejects_control_chars_in_ssid(self):
        res = self._validate("wlo1", "Bad\rSSID", "validpass123!", "g", "6", "10.42.0.0/24")
        assert res.returncode != 0

    def test_rejects_non_ascii_password(self):
        res = self._validate("wlo1", "MyAP", "passwörd123", "g", "6", "10.42.0.0/24")
        assert res.returncode != 0
