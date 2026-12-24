# Changelog

## [1.0.4] - 2026-12-24

### Security

- Isolated hotspot clients with dedicated iptables chains (`OMNISPOT_IN`,
  `OMNISPOT_FWD`, `OMNISPOT_NAT`): explicitly drop non-DNS/DHCP input on `ap0`
  even without an external host firewall, reject forwarding from `ap0` to
  private/VPN/Tailscale/Docker/link-local subnets, and disable IPv6 on `ap0`.
- Restricted the installed polkit rule to local active admin users (`wheel` or
  `sudo`) and locked `omnispot-helper` to its dedicated private `/24` subnet
  allowlist to prevent arbitrary route hijacking.
- Hardened `omnispot-helper` with pinned `PATH`/`LC_ALL`, exclusive `flock`
  locking on `/run/omnispot.lock`, strict channel/SSID/ASCII-password
  validation, `--no-hosts --bogus-priv --domain-needed` for `dnsmasq`, and
  cleanup of `/run/omnispot/hostapd.conf` and `/run/omnispot/leases` on stop.
- Replaced `Math.random()` in the UI password generator with a new
  `hotspot.py genpass` backend command backed by Python's `secrets` CSPRNG.
- Ignored `HOTSPOT_RUN`/`HOTSPOT_HELPER` environment overrides when running as
  root, ran backend invocations with `python3 -I`, installed system files
  atomically as `root:root` without following symlinks, and checked helper
  permissions/symlink status in `helper_installed()`.
- Rendered dynamic strings (error text, upstream SSIDs, client hostnames/IPs)
  as `Text.PlainText` in `HotspotPanel.qml` and hid revealed passwords when the
  panel closes.

### Fixed

- Made `settings.json` writes atomic (`0o600` inside `0o700` config dir) to
  prevent concurrent 2-second status polls from reading a truncated file and
  regenerating credentials.
- Handled escaped colons (`\:`) in `nmcli -t` output for Wi-Fi connection names
  and excluded `ap0` from uplink detection.
- Verified `/proc/<pid>/comm == "hostapd"` in `is_active()` so stale/recycled
  PIDs are not reported as an active hotspot.
- Validated existing settings (types and control characters) in
  `ensure_settings()` and `cmd_start()` before piping parameters to the helper.
- Preserved unsaved draft edits in `HotspotPanel.qml` when starting or stopping
  the hotspot, cleared `OMNISPOT_PASS` from `runner.environment` immediately
  after execution, and aligned UI draft validation with UTF-8 byte length and
  printable ASCII rules.

### Updating

Run `omarchy plugin update omnispot.omarchy`, then `omarchy restart shell`
and click **Set up** in the hotspot panel (or run `python3 lib/hotspot.py setup`)
to install the updated `omnispot-helper` and polkit rule.

## [1.0.3] - 2026-11-06

### Fixed

- Fixed the hotspot icon appearing below the bar after an Omarchy update.
  Use the bar's built-in glyph renderer to center the icon by its painted
  bounds, avoiding a binding loop in the custom icon renderer.
- Qualified the bar icon's theme color references to avoid a QML name conflict
  and preserve the accent color when the hotspot is active.

### Updating

Run `omarchy plugin update omnispot.omarchy`, then `omarchy restart shell`
to replace the shell's cached QML components.

[1.0.4]: https://github.com/NWGKGIT/omnispot/compare/v1.0.3...v1.0.4
[1.0.3]: https://github.com/NWGKGIT/omnispot/compare/v1.0.2...v1.0.3
