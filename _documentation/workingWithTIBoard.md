## Installs (on the Mac)

1. Serial driver (not needed on recent macOS): https://www.silabs.com/software-and-tools/usb-to-uart-bridge-vcp-drivers?tab=downloads
2. Demo visualizer: https://dev.ti.com/gallery/view/mmwave/mmWave_Demo_Visualizer/ver/3.6.0/
3. UniFlash (flash `.bin` images to the board): https://www.ti.com/tool/UNIFLASH
4. Radar Toolbox (source + prebuilt binaries + chirp configs): extract to `~/ti/radar_toolbox_4_20_00_07`.
   Plain files - no x86 needed to read, edit, or unzip them.

You do NOT need the mmWave SDK installed on the Mac (it is Windows/Linux only). It lives in the container.
Code Composer Studio (https://www.ti.com/tool/CCSTUDIO) is optional and not used by the container build; it is only
needed if you want TI's GUI or JTAG debugging.

## Building firmware (container)

The mmWave SDK 3.6.2 + TI compilers are 32-bit x86 Linux, so on Apple silicon they run under qemu-user
emulation. Use a podman machine / Docker Desktop with **QEMU** emulation (Rosetta can't run 32-bit).
Give the VM >= 4 GB RAM:

    podman machine stop qemu-machine && podman machine set --memory 6144 qemu-machine && podman machine start qemu-machine

Build the image once (~20-30 min under emulation; installers are slow):

    podman -c qemu-machine build --platform linux/amd64 -t ti-radar-env:4.20 -f Dockerfile.sdk .

Build the 3D People Tracking demo without compose (source is bind-mounted, output lands in `scratch/ti_radar/out`):

    mkdir -p scratch/ti_radar/out
    podman -c qemu-machine run --rm --platform linux/amd64 \
      -v ~/ti/radar_toolbox_4_20_00_07:/toolbox:ro \
      -v "$PWD/scratch/ti_radar/build_3d_people_tracking.sh":/usr/local/bin/build_3d_people_tracking:ro \
      -v "$PWD/scratch/ti_radar/out":/workspace/out \
      ti-radar-env:4.20 build_3d_people_tracking

Result: `scratch/ti_radar/out/3d_people_tracking/3D_people_track_6843_demo.bin` -> flash with UniFlash
(see the demo's user guide for the flash-mode switch settings). The `out/` folder is gitignored.

Status: the build is reproducible (two clean builds give byte-identical output) and the radar front-end firmware
inside matches TI's prebuilt exactly, but the ARM/DSP code is ~0.6% larger than TI's prebuilt (embedded absolute
source paths and possibly a different SDK/XDC config) and it has NOT yet been tested on hardware.

### Day-to-day with compose (no rebuilds)

`compose.ti.yaml` keeps one long-running container so builds start instantly. The toolbox, the build script
and the output folder (`scratch/ti_radar/out`) are bind-mounted, so editing any of them never needs an image rebuild.

    alias tic='podman -c qemu-machine compose -f compose.ti.yaml'
    tic up -d                                # starts it; only builds the image if it doesn't exist
    tic exec ti build_3d_people_tracking     # build the demo (edit source on the Mac between runs)
    tic exec ti bash                         # shell in the container
    tic down                                 # stop (the image stays)

Only run `tic build` when `Dockerfile.sdk` itself changes. Use `TOOLBOX_DIR=/path tic up -d` to point at a different toolbox copy.

`build_3d_people_tracking` stages: `dss`, `mss`, `image` (default `all`). `SKIP_COMPILE=1` relinks only.

To modify the demo, edit the C under `.../People_Tracking/3D_People_Tracking/src/6843/{mss,dss,common}` and
`source/ti/custom_sdk_files/sdk3/`. Note `compose.ti.yaml` mounts the toolbox read-write, so edits change your
original copy; to keep it pristine, copy it and start with `TOOLBOX_DIR=/path/to/copy tic up -d`.

## Notes / gotchas found

- The 32-bit installers exit 127 with no output unless the `:i386` libs are installed.
- The SDK installer itself installs the ARM compiler (16.9.6 LTS); only the C6000 8.3.3 compiler is a separate install.
- `MMWAVE_SDK_INSTALL_PATH` must end in `/packages`.
- XDC `configuro` writes generated files next to the `.cfg`, so the build script runs it on a copy.
- `out2rprc` only exists as a Windows .NET exe; the container uses `mono-runtime` to run it.
- Chirp configs for the AOP: `.../3D_People_Tracking/chirp_configs/AOP_*.cfg`.


## Running the vitals_reader.py:

- example command:
```
uv run python scratch/ti_radar/vitals_reader.py \
  /dev/cu.usbserial-0136FEBF0 /dev/cu.usbserial-0136FEBF1 \
  ~/ti/radar_toolbox_4_20_00_07/source/ti/examples/Industrial_and_Personal_Electronics/Vital_Signs/Vital_Signs_With_People_Tracking/chirp_configs/vital_signs_AOP_2m.cfg
```

## Running patient_tracker with the board on a Mac (script in the ROS container)

The container runs in a Linux VM that can't see the Mac's USB serial ports, so forward them over TCP and
point the node at `socket://` URLs. On the Mac (the board is a CP2105 dual UART; find the names with
`ls /dev/cu.usbserial*`, the `...0` port was the CLI port and `...1` the data port):

    uv run python devops/serial_tcp_bridge.py \
        /dev/cu.usbserial-0136FEBF0:115200:5001 /dev/cu.usbserial-0136FEBF1:921600:5002

(Identify the CLI port by sending a newline at 115200: it answers `mmwDemo:/>`. The other one streams frames
starting with `02 01 04 03 06 05 08 07` at 921600.) Then start the stack and the node. Put the Vital Signs
`.cfg` files in `radar_configs/` (gitignored, TI-licensed):

    docker-compose -f compose.ros2bridge.yaml up --build -d
    docker exec -it ros2_ros2bridge bash -c 'source /opt/ros/humble/setup.bash && \
      python3 /root/ros2_ws/src/patient_tracker.py --ros-args \
        -p cli_port:=socket://host.containers.internal:5001 \
        -p data_port:=socket://host.containers.internal:5002 \
        -p cfg_file:=/root/ros2_ws/radar_configs/vital_signs_AOP_2m.cfg'

**The board accepts only ONE configuration per reset.** Sending the cfg a second time leaves it hung (no frames, CLI
silent) until you press its reset button. So: press reset, run once with the cfg, and for every run after that skip the
cfg by adding `-p configure:=false` to the node (no `cfg_file` needed), or `--no-config` to
`scratch/ti_radar/vitals_reader.py`. Reset again only if you want to change the cfg or the board stops responding. If
the board is silent the node logs a warning after 5 s, and configuring a hung board fails immediately with a
"press the reset button" error. (This matches TI forum reports for related demos; see the E2E threads on
reconfiguring an IWR6843 after `sensorStart`.)

Use `host.docker.internal` instead of `host.containers.internal` with Docker Desktop. The board must be flashed
with the Vital Signs firmware (`vital_signs_tracking_6843AOP_demo.bin`). Stand within ~2 m of the board for
vitals to appear; with nobody in range `patients/active` stays empty. On a Linux machine with the board plugged
in you can skip the bridge: add the board's `/dev/ttyUSB*` ports under `devices:` in `compose.ros2bridge.yaml`
and pass those paths as `cli_port` / `data_port`.

### How "patient left the room" is detected

The firmware keeps sending vitals even when the room is empty (stuck on a far range bin, with random-looking
heart / breath values), so vitals alone can't tell whether anyone is there. When the tracker drops a person it omits
them from its target list (TLV 1010), so `shared_lib` accepts a vitals reading only while that patient id is in the
target list, and drops a patient about 1 s after their track disappears (same rule as TI's GUI: zero tracks means no
patient). Measured on the AWR6843AOP with `vital_signs_AOP_2m.cfg`: the track dropped as soon as the person left the
tracking box, while vitals kept arriving for the next 75 s. The cfg limits the tracker to one track
(`trackingCfg 1 2 800 1 ...`: the 4th value is the max number of tracks), so a second person is not picked up until
that is raised (this needs a board reset and a fresh config).

