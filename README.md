# IR Pilot: Cisco IR1101 Console

![IR Pilot dashboard](screenshot.png)

A desktop app for SSH-ing into Cisco IR1101 routers (IOS-XE), with a live dashboard and one-click buttons.

## Start it
- **Windows:** double-click `Start IR Pilot (Windows).bat`. The first run sets itself up (needs Python 3.9+ from python.org).
- **Raspberry Pi / Linux:** `./start_ir_pilot.sh`
- **No router handy?** Click **Try the demo router** or run `ir_pilot.py --demo`.

## What's inside
- **Dashboard:** the hostname, IOS-XE version, uptime, CPU, memory and temperature, plus a WAN Ethernet card. That card shows up/down status, IP, speed and duplex, live RX/TX rates and a live throughput graph. It also shows input and output errors, CRC errors and drops, with errors turning amber or red. There is also a cellular card (RSRP, RSRQ, SINR, RSSI, carrier, band and signal bars) and a list of every interface. Click an interface to graph it.
- **Easy Buttons:**
  - *Power & config:* Reload now (with optional save first), Schedule reload, Cancel reload, Save config, Back up the config to a file
  - *WAN:* Bounce port, Clear counters, Renew DHCP, Interface details
  - *Ping & trace,* sent from the router itself
  - *Cellular:* Radio, network, connection, Reset modem
  - *Look around:* Routes, logs, ARP, NAT, running config, inventory, clock, users
- **Terminal:** run any IOS command, with ↑/↓ history and a Config mode switch. When the router asks a yes/no question, you can type the answer.
- **Activity:** a timestamped log of everything the app did.

## Notes
- The router needs SSH enabled (`ip ssh version 2`, `transport input ssh` on the vty lines) and a user with privilege 15. Otherwise, enter the enable secret.
- Saved routers are stored in `~/.irpilot/devices.json` (host, port and username only). **Passwords are never saved.**
- Live rates come from the byte counters, so they're accurate no matter what load-interval is set. IOS-XE refreshes those counters every few seconds, so a 5-second refresh works best.
- **Tip:** before a risky change, click **Schedule reload… → 10 min**. If you lock yourself out, the router reboots back to its saved config. If the change works, click **Cancel scheduled reload**.
