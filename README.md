# OctoPrint Crash Resume

Continues a print after OctoPrint, its container or its computer crashed, as long as the printer stayed on.

The plugin remembers which gcode lines were sent. After the crash it asks the printer for its position, finds the matching line in the file and continues from there, without homing. If the match is not clear, it refuses.

**Experimental.** Developed and tested on one printer, an Ender 3 V2 Neo with MRiscoC Marlin 2.1.4. Stay next to the printer when you resume.

It does not help if the printer itself lost power, or for prints from the SD card.

## Install

Needs OctoPrint 2.0 or newer and Python 3.10 or newer.

1. In OctoPrint, open Settings > Plugin Manager > Get More > "... from URL" and enter:

       https://github.com/Yelinz/OctoPrint-CrashResume/archive/main.zip

2. Open Settings > GCODE Scripts and make sure "Before print job starts" is empty. OctoPrint also runs it before a resumed print, and a `G28` there would home into the part. The plugin refuses to resume while it contains commands. Put them in your slicer's start gcode instead.

## Use

After a crash, connect the printer. The **Crash Resume** panel appears in the sidebar. It is hidden when there is nothing to resume.

![Panel showing the line the print can resume at](docs/panel.png) ![Panel with warnings after a long outage](docs/panel_warnings.png)

1. **Check if it can resume** compares the printer with the file. Nothing moves.
2. **Resume print** continues from the line shown. If there are warnings, accept them first. The check is valid for 60 seconds.
3. **Discard** drops the interrupted print. The file is kept.

Expect a visible line in the print where it resumed. The longer the part cooled, the weaker the bond at that layer.

## When it refuses

- The printer's position matches none of the last lines sent, or the printer restarted and lost it. This always happens with OctoPrint's virtual printer.
- Nothing had been printed yet, for example during heat-up. Start the print again instead.
- The printer stood still for more than 9 minutes. After 10 minutes the motors switch off and the head could have moved.
- The nozzle or bed has cooled down or has a different target temperature.
- The gcode file changed, or contains commands the plugin does not know.
- Resuming could repeat something that must not happen twice: extrusion, or one of the commands below.

### Commands it checks

`G10` `G11` `G12` `G27` `G28` `G29` `G60` `G61` `M0` `M1` `M18` `M25` `M84` `M600` `M601` `M701` `M702`, and `M486` with `P`, `C`, `U` or `R`.

Only the lines between the printer's position and the last line sent count. Your files can contain these commands: `M84` in the end gcode does not stop you from resuming a print that crashed before it.

## Long outages

Turn on "Allow resuming after a long outage" in the settings. A long standstill and cold heaters then become warnings that you have to accept. The printer lifts, heats up, purges beside the part and continues. It never homes.

Check first that the head and bed have not moved and that the part still sticks to the bed. The purge line assumes a print head about the size of an Ender 3's. For a wider one, turn off "Purge as a line on the bed".

Cancelling during the heat-up does not stop the commands that are already queued.

## Settings

In OctoPrint, open Settings > Crash Resume. In `config.yaml` they are under `plugins: crashresume:` with these names:

| Setting | Default | Meaning |
|---|---|---|
| `assisted_resume` | `false` | Allow resuming after a long outage |
| `stepper_timeout_s` | `600` | How long the motors stay on without movement, sent as `M84 S600` when a print starts. `0` leaves the printer's own value |
| `restore_timeout_s` | `120` | Value restored when the print ends |
| `gap_margin_s` | `60` | Safety margin subtracted from the motor timeout |
| `confirm_ttl_s` | `60` | How long a check stays valid |
| `auto_confirm` | `false` | Resume right after a check that has no warnings |
| `keep_days` | `7` | How long the records of old prints are kept |
| `probe_on_startup` | `false` | Ask the printer for the last line it accepted when OctoPrint starts. Needs autoconnect off |

These apply only to an assisted resume:

| Setting | Default | Meaning |
|---|---|---|
| `lift_mm` | `15` | Height above the tallest printed part while travelling |
| `purge_mm` | `20` | Filament to purge. TPU may need more |
| `purge_feed` | `150` | Purge speed in mm/min. Keep it low for TPU |
| `purge_line` | `true` | Purge as a line on the bed if there is room, otherwise in the air |
| `park_margin` | `10` | Distance in mm between the part and the place it purges in the air |
| `retract_mm` | `0.8` | Retraction after the purge, if the file has none |

## API

The panel uses these calls. They need the PRINT permission.

```sh
URL=http://localhost:5000/api/plugin/crashresume
curl -H "X-Api-Key: $KEY" -H "Content-Type: application/json" -d '{"command":"resume"}' $URL
curl -H "X-Api-Key: $KEY" $URL    # shows the result and its token
curl -H "X-Api-Key: $KEY" -H "Content-Type: application/json" -d '{"command":"confirm","token":"<token>"}' $URL
```

Add `"acknowledge": true` to `confirm` if there are warnings. `{"command":"discard"}` drops the interrupted print.

## Tests

With OctoPrint's Python:

```sh
python -m unittest discover -s tests
python tests/integration.py file.gcode
```

The second one kills a real OctoPrint in the middle of a print on a simulated printer, resumes, and checks that no line was skipped or repeated.

## License

AGPL-3.0-or-later
