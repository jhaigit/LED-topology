# Deployment

systemd units for running LED Topology services under an unprivileged
`ltp` account. Paths assume the repo is checked out at
`/home/ltp/LED-topology` with a venv at `venv/` — adjust `ExecStart` and
config paths if yours differ.

## One-time host setup (admin)

```bash
sudo apt install -y python3-venv git avahi-daemon avahi-utils
sudo apt install -y libopenblas0               # 32-bit Raspberry Pi OS only, see below
sudo useradd -m -s /usr/sbin/nologin ltp     # if the account doesn't exist
sudo usermod -aG dialout ltp                  # serial-sink host only
sudo usermod -aG i2c ltp                       # thermal-source host only
sudo usermod -aG bluetooth ltp                 # radar-source host only
# thermal host also needs I2C enabled: raspi-config -> Interface Options -> I2C
```

The `ltp` account needs no sudo and should not get any.

On 32-bit Raspberry Pi OS, pip takes NumPy from piwheels, and that build uses
the system's OpenBLAS. Without `libopenblas0` the services fail with
`libopenblas.so.0: cannot open shared object file` (2pi, Trixie, 2026-12-22).

## Install (as ltp)

```bash
sudo -u ltp -H bash      # not "sudo -i": the account's shell is nologin
cd ~
git clone https://github.com/jhaigit/LED-topology.git ~/LED-topology
cd ~/LED-topology
python3 -m venv venv
venv/bin/pip install -e ".[controller,serial]"
mkdir -p ~/.config/ltp
# on a thermal-sensor host, include the thermal extra:
#   venv/bin/pip install -e ".[thermal]"
# on a radar (LD2410C, Bluetooth) host, the radar extra:
#   venv/bin/pip install -e ".[radar]"
```

- A host that only runs the serial sink fleet can install `".[serial]"` alone.
- `~/.config/ltp` must exist before the controller or fleet service starts:
  their units list it in `ReadWritePaths`, and systemd does not start a unit
  when such a path is missing.
- If the environment was made with `activate.sh` it is `.venv-<host>/`, not
  `venv/`, and `activate.sh` does not install `cryptography`: run the `pip
  install` line above with `.venv-<host>/bin/pip`. Use that name in the
  commands here and in `ExecStart` of the units, or the service fails with
  `status=203/EXEC`.

Check the compiled libraries before going on:

```bash
venv/bin/python -c "import numpy, serial, ltp_serial_sink.enrollment; print('ok')"   # serial host
venv/bin/python -c "import numpy, scipy.ndimage, cryptography; print('ok')"          # controller host
```

## Controller configuration

Generate credentials and write `~/controller.yaml` (see
`configs/controller-example.yaml` for all options):

```bash
venv/bin/ltp-controller --hash-password     # hash for web.auth users
venv/bin/ltp-controller --generate-token    # bearer token for scripts/HA
chmod 600 ~/controller.yaml
```

A non-loopback `web.host` requires the auth block (HTTPS then enables
itself, generating a self-signed cert into `~/.config/ltp/` on first
run) — or an explicit `allow_insecure_http: true` to accept cleartext.
The controller refuses to start otherwise. Verify interactively once:

```bash
venv/bin/ltp-controller -c ~/controller.yaml
# expect: Web interface available at https://...
```

## Serial sink fleet configuration

Write `~/serial-fleet.yaml` (see `configs/serial-fleet-example.yaml`).
Fleet mode probes matching USB serial ports and runs one sink per LTP
device found; names come from the devices themselves.

Only adapters listed in `usb_ids` are probed; the example lists the CH340, the
Uno R3 and the Teensy, so add any other (compare with `lsusb`). For a host with
only Teensys this is enough:

```yaml
fleet:
  scan:
    include: ["/dev/ttyACM*"]
    usb_ids: ["16c0:0483"]     # Teensy USB serial
```

Check that the device answers, with the fleet service stopped (it holds the
port):

```bash
venv/bin/python -m ltp_serial_cli /dev/ttyACM0 info
```

## Thermal source configuration

No config file — options are CLI flags on `ExecStart` in
`ltp-thermal-source.service` (`--name`, `--rate`, `--palette`, `--bus`,
`--address 0x69`; add `--sink host:port` to push to a fixed sink instead of
advertising for the controller to route). Verify the sensor is visible first:

```bash
i2cdetect -y 1        # expect 0x69 (or 0x68 with AD_SELECT low)
venv/bin/ltp-thermal-source            # Ctrl-C after it advertises
```

## Radar source configuration

No config file — options are CLI flags on `ExecStart` in
`ltp-radar-source.service` (`--address` to pin one radar, `--dimensions` 60 or
16x16, `--mode presence|distance|gates`, `--max-range`, `--password` if it was
changed from the factory `HiLink`; `--sink host:port` as for the thermal
source). The host needs a Bluetooth adapter and `bluetoothd` running. Close
the HLKRadarTool app on any phone first: a BLE peripheral like this one
usually takes one connection at a time (not yet checked on the radar). Find the radar and watch its reports before starting the service:

```bash
venv/bin/ltp-radar-source --scan       # lists HLK-LD2410_xxxx with address and RSSI
venv/bin/ltp-radar-source --monitor -a AA:BB:CC:DD:EE:FF   # Ctrl-C to stop
```

Pin the radar with `--address` on `ExecStart` once it is found, and point
`ExecStart` at the venv the radar extra was installed into (on 3pi that is
`.venv-3pi`, not `venv/`). See `src/ltp_radar_source/README.md`.
If the radar is never found after a restart and the log names no stale link,
check `bluetoothctl info <address>`: `Connected: yes` with no source running
means BlueZ still holds it; `bluetoothctl disconnect <address>` frees it.

## System audio source configuration

Shows what a host is playing. Unlike the other services it belongs to the
user whose session plays the sound, not to `ltp`: the sound server is that
user's, and another account cannot reach it. It is therefore a systemd *user*
unit, installed by that user, without sudo.

The recording is made by `parec` (package `pulseaudio-utils`) or, if that is
not there, by `pw-record` (package `pipewire-bin`). Of the Python extras,
`media-lite` is enough; the `media` extra and PortAudio are not needed. Ubuntu Desktop and Raspberry Pi OS with desktop have
a sound server; Raspberry Pi OS Lite needs one first:

```bash
sudo apt install pulseaudio-utils
sudo apt install pipewire pipewire-pulse wireplumber   # Raspberry Pi OS Lite only
venv/bin/pip install -e ".[media-lite]"
```

A program that plays straight to the ALSA hardware, past the sound server,
is not heard. Try it first, with something playing:

```bash
venv/bin/ltp-media-source-group --system-audio -v \
    --audio-viz "Desktop:spectrum_matrix:16x16"        # Ctrl-C to stop
```

It takes the default output, and under PipeWire follows when that changes
(under PulseAudio proper it stays with the one it started on). To pin one,
give its name from `pactl list short sinks`: `--system-audio NAME`. In a YAML
file for `--config` the same is `input_type: system_audio`, and
`input_device: NAME` to pin one.

Then adapt `ExecStart` in `ltp-system-audio-source.service` (path of the venv,
name and size of the display) and:

```bash
mkdir -p ~/.config/systemd/user
cp deploy/ltp-system-audio-source.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now ltp-system-audio-source
journalctl --user -u ltp-system-audio-source -f
sudo loginctl enable-linger "$USER"     # only if it is to run with nobody logged in
```

### When the sound plays under another account

On a media player the services usually run as `ltp` and the sound plays in
another user's session, say `tv`. Give that user a copy of the repo of its
own. Do not run it from `/home/ltp`: the directory holds the controller's
configuration and keys and should not be opened to other accounts.

As an admin: `sudo apt install git python3-venv pulseaudio-utils`. Then logged
in as `tv`, in a terminal of its own session:

```bash
cd ~
git clone https://github.com/jhaigit/LED-topology.git
cd LED-topology
python3 -m venv venv
venv/bin/pip install -e ".[media-lite]"
```

and install the user unit as above; its path is `~/LED-topology/venv`, so
only the sources in `ExecStart` need adapting. It starts when `tv` logs in,
automatic log-in included, and stops at log-out.

If the environment was made with `activate.sh`, it is not `venv/` but
`.venv-<host>/`, for example `.venv-block/`. Use that name in the commands
here and in the unit, or the service fails with `status=203/EXEC`:

```bash
sed -i "s#LED-topology/venv/#LED-topology/.venv-$(hostname -s)/#" \
    ~/.config/systemd/user/ltp-system-audio-source.service
systemctl --user daemon-reload
systemctl --user restart ltp-system-audio-source
```

`systemctl --user` needs the user's own session and fails under `sudo -u tv`
or `su tv`. From another account use `sudo machinectl shell tv@` (package
`systemd-container`). This copy is updated separately from the one of `ltp`:

```bash
cd ~/LED-topology && git pull && venv/bin/pip install -e ".[media-lite]"
systemctl --user restart ltp-system-audio-source
```

### One source for each shape of display

Give a strip a source of its own instead of routing it one made for a matrix.
The controller fits a matrix to a strip by laying its rows end to end, so the
bars of a 16x16 spectrum come out as one or a few bright LEDs per row.
`--audio-viz` can be given several times, for one recording and one service:

```ini
ExecStart=%h/LED-topology/venv/bin/ltp-media-source-group --system-audio \
    --audio-viz "TV Audio:spectrum_matrix:16x16" \
    --audio-viz "TV Audio Strip:spectrum:160"
```

## Enable the services (admin)

```bash
sudo cp deploy/ltp-controller.service deploy/ltp-serial-sink-fleet.service \
        deploy/ltp-thermal-source.service deploy/ltp-radar-source.service \
        /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ltp-controller
sudo systemctl enable --now ltp-serial-sink-fleet   # serial hosts only
sudo systemctl enable --now ltp-thermal-source       # thermal-sensor hosts only
sudo systemctl enable --now ltp-radar-source         # radar (LD2410C) hosts only
journalctl -u ltp-controller -f
```

## Firewall

Inbound: `8080/tcp` (web UI/API). mDNS discovery needs `5353/udp`
multicast. Serial fleet hosts need `7420/tcp` for enrollment from the
controller's Fleets tab. Sink hosts additionally use dynamically-assigned TCP/UDP
ports for control/data — on a firewalled sink host, pin them in the
sink config instead of using auto ports.

## Upgrades

```bash
sudo -u ltp -H bash -c 'cd ~/LED-topology && git pull && venv/bin/pip install -qe ".[controller,serial]"'
sudo systemctl restart ltp-controller ltp-serial-sink-fleet
# thermal-sensor host: add the thermal extra + restart its unit
#   sudo -u ltp -H bash -c 'cd ~/LED-topology && git pull && venv/bin/pip install -qe ".[thermal]"'
#   sudo systemctl restart ltp-thermal-source
```

Then hard-refresh any open browser tabs.
