# BMW-i3-REX
Reverse engineering of the BMW i3 range extender generator to allow it to be used outside of the parent vehicle. e.g use as a static generator or in an ev / hybrid conversion project.

First part of the project will be to rescue my Rex from the field!

<img width="4096" height="2304" alt="Rexy1" src="https://github.com/user-attachments/assets/b65e7db5-c0e8-4279-8003-aa22513f71e4" />

## Software

Included in this repo are detailed CAN maps and test software for both the REME (inverter) and RDME (engine ecu) based on reverse engineering of the BMW oem firmware. 

Note : Neither module includes any type of immobiliser or crypto challenge. They run over plain CAN commands at 500 kbit/s.

Even includes a sexy control panel : 

<img width="1897" height="871" alt="rex_dash" src="https://github.com/user-attachments/assets/e19849b0-78de-4aba-830a-c56d2c0ca0a2" />

## Repo layout

- [`Software/Control/README.md`](Software/Control/README.md) — bench tool, browser dashboard, and tests
- [`Software/REME/`](Software/REME/) — REME CAN specification, limits, and DBC
- [`Software/RDME/`](Software/RDME/) — RDME CAN specification, limits, audits, and DBC

## Quick start

From `Software/Control/`: `python3 reme_dash.py --demo`

## Safety

High voltage can be present on the range-extender hardware. This software is for bench use only. No warranty is provided.
