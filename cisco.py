"""
cisco.py - SSH session + output parsers for Cisco IR1101 (IOS-XE) routers.

The GUI never talks to Netmiko directly; it goes through DeviceSession
(real router) or DemoSession (fake router for trying the app at home).
"""

import random
import re
import threading
import time

try:
    from netmiko import ConnectHandler
except ImportError:  # app still opens; Connect will explain what's missing
    ConnectHandler = None


# --------------------------------------------------------------------------
#  Sessions
# --------------------------------------------------------------------------

class DeviceSession:
    """A live SSH session to one router. All calls are serialized by a lock,
    so the dashboard poller and the buttons can share one connection."""

    demo = False

    def __init__(self, host, username, password, port=22, secret=""):
        self.host = host
        self.username = username
        self.password = password
        self.port = int(port or 22)
        self.secret = secret or ""
        self.conn = None
        self.lock = threading.Lock()

    # -- connection -------------------------------------------------------
    def connect(self):
        if ConnectHandler is None:
            raise RuntimeError("The 'netmiko' package is not installed. Run: pip install netmiko")
        self.conn = ConnectHandler(
            device_type="cisco_xe",
            host=self.host,
            port=self.port,
            username=self.username,
            password=self.password,
            secret=self.secret,
            conn_timeout=15,
            auth_timeout=20,
            banner_timeout=20,
            keepalive=30,
            fast_cli=False,
        )
        # Most show/clear/reload commands need privileged (#) mode.
        if not self.conn.check_enable_mode():
            self.conn.enable()
        # Long outputs (show run) shouldn't page with --More--
        self.conn.send_command("terminal length 0")
        return self.prompt()

    def prompt(self):
        with self.lock:
            return self.conn.find_prompt()

    def is_alive(self):
        try:
            return bool(self.conn) and self.conn.is_alive()
        except Exception:
            return False

    def disconnect(self):
        try:
            if self.conn:
                self.conn.disconnect()
        except Exception:
            pass
        self.conn = None

    # -- commands ---------------------------------------------------------
    def run(self, command, read_timeout=30):
        with self.lock:
            return self.conn.send_command(command, read_timeout=read_timeout)

    def config(self, commands):
        if isinstance(commands, str):
            commands = [c for c in commands.splitlines() if c.strip()]
        with self.lock:
            return self.conn.send_config_set(commands, read_timeout=30)

    def save(self):
        with self.lock:
            return self.conn.send_command("write memory", read_timeout=60)

    def _answer_prompts(self, first_output, answers):
        """Walk through IOS [yes/no] and [confirm] prompts."""
        transcript = first_output
        out = first_output
        for _ in range(5):
            low = out.lower()
            if "[yes/no]" in low or "save?" in low:
                out = self.conn.send_command_timing(answers.get("yesno", "no"), read_timeout=60)
            elif "[confirm]" in low:
                out = self.conn.send_command_timing("", read_timeout=15)
            else:
                break
            transcript += out
        return transcript

    def clear_counters(self, interface):
        with self.lock:
            out = self.conn.send_command_timing(f"clear counters {interface}", read_timeout=15)
            return self._answer_prompts(out, {})

    def reload(self, save_first=False, in_minutes=None):
        """Reload now (connection will drop) or schedule 'reload in N'."""
        cmd = "reload" if not in_minutes else f"reload in {int(in_minutes)}"
        with self.lock:
            try:
                out = self.conn.send_command_timing(cmd, read_timeout=20)
                out = self._answer_prompts(out, {"yesno": "yes" if save_first else "no"})
            except Exception as e:  # dropped connection == reload started
                if in_minutes:
                    raise
                out = f"Connection closed by router ({type(e).__name__}) - reload is under way."
        if not in_minutes:
            self.conn = None
        return out

    def cancel_reload(self):
        with self.lock:
            out = self.conn.send_command_timing("reload cancel", read_timeout=15)
            return self._answer_prompts(out, {})

    def ping(self, target, count=5, size=None, source=None):
        cmd = f"ping {target} repeat {int(count)}"
        if size:
            cmd += f" size {int(size)}"
        if source:
            cmd += f" source {source}"
        return self.run(cmd, read_timeout=30 + int(count) * 3)

    def traceroute(self, target):
        return self.run(f"traceroute {target} numeric", read_timeout=180)

    def bounce_interface(self, interface):
        return self.config([f"interface {interface}", "shutdown", "no shutdown"])

    def renew_dhcp(self, interface):
        return self.run(f"renew dhcp {interface}", read_timeout=30) or "DHCP renew requested."

    def modem_reset(self, slot="0/1/0"):
        with self.lock:
            out = self.conn.send_command_timing(f"cellular {slot} lte modem-reset", read_timeout=20)
            return self._answer_prompts(out, {}) or "Modem reset sent. The cellular link will be down for 1-2 minutes."


# --------------------------------------------------------------------------
#  Parsers  (forgiving: anything not found comes back as None)
# --------------------------------------------------------------------------

def _m(pattern, text, group=1, flags=re.M | re.I, cast=None):
    m = re.search(pattern, text or "", flags)
    if not m:
        return None
    val = m.group(group).strip()
    if cast:
        try:
            return cast(val)
        except ValueError:
            return None
    return val


def parse_version(text):
    host_up = re.search(r"^(\S+) uptime is (.+)$", text or "", re.M)
    return {
        "hostname": host_up.group(1) if host_up else None,
        "uptime": host_up.group(2).strip() if host_up else None,
        "version": _m(r"Cisco IOS XE Software, Version (\S+)", text)
                   or _m(r"Version ([\w.()]+)", text),
        "model": _m(r"^cisco (\S+) \(", text),
        "serial": _m(r"Processor board ID (\S+)", text),
        "reload_reason": _m(r"Last reload reason: (.+)$", text),
        "image": _m(r'System image file is "([^"]+)"', text),
    }


def parse_interface(text):
    head = re.search(r"^(\S+) is ([\w ]+?), line protocol is (\w+)", text or "", re.M)
    d = {
        "name": head.group(1) if head else None,
        "status": head.group(2).strip() if head else None,
        "protocol": head.group(3) if head else None,
        "description": _m(r"Description: (.+)$", text),
        "mac": _m(r"address is ([0-9a-f]{4}\.[0-9a-f]{4}\.[0-9a-f]{4})", text),
        "ip": _m(r"Internet address is ([\d./]+)", text),
        "mtu": _m(r"MTU (\d+) bytes", text, cast=int),
        "bw_kbit": _m(r"BW (\d+) Kbit", text, cast=int),
        "duplex": _m(r"((?:Full|Half|Auto)[- ][Dd]uplex)", text),
        "speed": _m(r"(?:Full|Half|Auto)[- ][Dd]uplex, ([^,\n]+)", text),
        "media": _m(r"media type is ([^\n,]+)", text),
        "in_rate_bps": _m(r"input rate (\d+) bits/sec", text, cast=int),
        "out_rate_bps": _m(r"output rate (\d+) bits/sec", text, cast=int),
        "in_pkts": _m(r"(\d+) packets input, \d+ bytes", text, cast=int),
        "in_bytes": _m(r"\d+ packets input, (\d+) bytes", text, cast=int),
        "out_pkts": _m(r"(\d+) packets output, \d+ bytes", text, cast=int),
        "out_bytes": _m(r"\d+ packets output, (\d+) bytes", text, cast=int),
        "in_errors": _m(r"(\d+) input errors", text, cast=int),
        "crc": _m(r"(\d+) CRC", text, cast=int),
        "out_errors": _m(r"(\d+) output errors", text, cast=int),
        "in_drops": _m(r"Input queue: \d+/\d+/(\d+)/", text, cast=int),
        "out_drops": _m(r"Total output drops: (\d+)", text, cast=int),
        "resets": _m(r"(\d+) interface resets", text, cast=int),
        "last_clear": _m(r'Last clearing of "show interface" counters (\S+)', text),
        "reliability": _m(r"reliability (\d+)/255", text, cast=int),
    }
    return d


_BRIEF_RE = re.compile(
    r"^(\S+)\s+(\S+)\s+(YES|NO)\s+(\S+)\s+(administratively down|up|down|deleted)\s+(up|down)\s*$",
    re.M,
)


def parse_ip_brief(text):
    rows = []
    for m in _BRIEF_RE.finditer(text or ""):
        rows.append({
            "name": m.group(1), "ip": m.group(2), "method": m.group(4),
            "status": m.group(5), "protocol": m.group(6),
        })
    return rows


def parse_cpu(text):
    m = re.search(r"five seconds: (\d+)%.*?one minute: (\d+)%.*?five minutes: (\d+)%", text or "", re.S)
    if not m:
        return None
    return {"5s": int(m.group(1)), "1m": int(m.group(2)), "5m": int(m.group(3))}


def parse_memory(text):
    m = re.search(r"Processor Pool Total:\s*(\d+)\s+Used:\s*(\d+)\s+Free:\s*(\d+)", text or "")
    if not m:
        return None
    total, used = int(m.group(1)), int(m.group(2))
    return {"total": total, "used": used, "pct": round(used * 100 / total, 1) if total else 0}


def parse_cellular(radio_text, network_text=""):
    t = (radio_text or "") + "\n" + (network_text or "")
    return {
        "rssi": _m(r"Current RSSI\s*=\s*(-?\d+)", t, cast=int),
        "rsrp": _m(r"Current RSRP\s*=\s*(-?\d+)", t, cast=int),
        "rsrq": _m(r"Current RSRQ\s*=\s*(-?[\d.]+)", t, cast=float),
        "snr": _m(r"Current SNR\s*=\s*(-?[\d.]+)", t, cast=float),
        "rat": _m(r"Radio Access Technology\(RAT\) Selected\s*=\s*(\S+)", t),
        "band": _m(r"LTE Band\s*=\s*(\d+)", t),
        "operator": _m(r"^\s*Network\s*=\s*(.+)$", t),
        "service": _m(r"Current Service Status\s*=\s*(.+)$", t),
        "roaming": _m(r"Current Roaming Status\s*=\s*(.+)$", t),
        "ps_state": _m(r"Packet switched domain\(PS\) state\s*=\s*(.+)$", t),
    }


def parse_temps(text):
    temps = [int(x) for x in re.findall(r"(\d+)\s*Celsius", text or "")]
    return max(temps) if temps else None


def parse_ping(text):
    m = re.search(r"Success rate is (\d+) percent \((\d+)/(\d+)\)(?:, round-trip min/avg/max = (\d+)/(\d+)/(\d+) ms)?", text or "")
    if not m:
        return None
    return {
        "pct": int(m.group(1)), "ok": int(m.group(2)), "sent": int(m.group(3)),
        "min": m.group(4), "avg": m.group(5), "max": m.group(6),
    }


def signal_grade(rsrp):
    """LTE RSRP -> (label, bars 0-4)."""
    if rsrp is None:
        return ("No data", 0)
    if rsrp >= -80:
        return ("Excellent", 4)
    if rsrp >= -90:
        return ("Good", 3)
    if rsrp >= -100:
        return ("Fair", 2)
    if rsrp >= -110:
        return ("Poor", 1)
    return ("No signal", 0)


# --------------------------------------------------------------------------
#  Demo router - lets you click every button without a real IR1101
# --------------------------------------------------------------------------

class DemoSession:
    demo = True

    def __init__(self, *a, **k):
        self.host = "demo-ir1101"
        self.username = "admin"
        self.t0 = time.time()
        self.in_bytes = 18_442_190_331
        self.out_bytes = 2_904_118_772
        self.in_pkts = 21_004_551
        self.out_pkts = 9_884_120
        self.last = time.time()
        self.wan_up = True
        self.reload_at = None
        self.cleared = None
        self.rsrp = -88
        self.lock = threading.Lock()

    def connect(self):
        time.sleep(0.8)
        return "IR1101-DEMO#"

    def prompt(self):
        return "IR1101-DEMO#"

    def is_alive(self):
        return True

    def disconnect(self):
        pass

    def _tick(self):
        now = time.time()
        dt = max(0.1, now - self.last)
        self.last = now
        if not self.wan_up:
            return
        burst = 1 + 2.5 * (random.random() < 0.15)
        rx = random.uniform(4e6, 22e6) * burst      # bits/s
        tx = random.uniform(0.6e6, 3.5e6) * burst
        self.in_bytes += int(rx * dt / 8)
        self.out_bytes += int(tx * dt / 8)
        self.in_pkts += int(rx * dt / 8 / 900)
        self.out_pkts += int(tx * dt / 8 / 400)
        self.rsrp = max(-112, min(-74, self.rsrp + random.choice([-1, 0, 0, 1])))

    def _uptime(self):
        s = int(time.time() - self.t0) + 3 * 86400 + 4 * 3600 + 17 * 60
        d, s = divmod(s, 86400)
        h, s = divmod(s, 3600)
        return f"{d} days, {h} hours, {s // 60} minutes"

    def run(self, command, read_timeout=30):
        time.sleep(random.uniform(0.1, 0.3))
        c = command.strip().lower()
        self._tick()
        if c.startswith("show version"):
            return DEMO_VERSION.format(uptime=self._uptime())
        if c.startswith("show interfaces") and "gigabitethernet0/0/0" in c.replace(" ", ""):
            return self._wan()
        if c.startswith("show interfaces"):
            return "% Demo mode: only GigabitEthernet0/0/0 has live counters."
        if c.startswith("show ip interface brief"):
            g = "up                    up" if self.wan_up else "down                  down"
            return DEMO_BRIEF.format(g=g)
        if "processes cpu" in c:
            a = random.randint(3, 19)
            return f"CPU utilization for five seconds: {a}%/1%; one minute: {a-1 if a>3 else a}%; five minutes: 6%"
        if "processes memory" in c:
            used = 312_400_000 + random.randint(-2_000_000, 2_000_000)
            return f"Processor Pool Total:  1834223616 Used:  {used} Free:  {1834223616-used}"
        if "cellular" in c and "radio" in c:
            return DEMO_RADIO.format(rsrp=self.rsrp, rssi=self.rsrp + 23,
                                     rsrq=random.choice([-9, -10, -11, -12]),
                                     snr=round(random.uniform(8, 17), 1))
        if "cellular" in c and "network" in c:
            return DEMO_NETWORK
        if c.startswith("show environment"):
            return DEMO_ENV.format(t=random.randint(44, 49))
        if c.startswith("show run"):
            return DEMO_RUN
        if c.startswith("show log"):
            return DEMO_LOG
        if c.startswith("show ip route"):
            return DEMO_ROUTE
        if c.startswith("show reload"):
            if self.reload_at:
                return f"Reload scheduled in {max(0, int((self.reload_at-time.time())/60))} minutes by admin on vty0"
            return "No reload is scheduled."
        if c.startswith("ping"):
            n = int(_m(r"repeat (\d+)", c) or 5)
            ok = n if self.wan_up else 0
            if not ok:
                return f"Type escape sequence to abort.\nSending {n}, 100-byte ICMP Echos to {c.split()[1]}, timeout is 2 seconds:\n{'.'*n}\nSuccess rate is 0 percent (0/{n})"
            lo = random.randint(18, 25)
            return (f"Type escape sequence to abort.\nSending {n}, 100-byte ICMP Echos to {c.split()[1]}, timeout is 2 seconds:\n"
                    f"{'!'*n}\nSuccess rate is 100 percent ({n}/{n}), round-trip min/avg/max = {lo}/{lo+4}/{lo+11} ms")
        if c.startswith("traceroute"):
            time.sleep(1.2)
            return DEMO_TRACE.format(t=c.split()[1])
        if c.startswith("renew dhcp"):
            return ""
        if c.startswith("write"):
            time.sleep(0.8)
            return "Building configuration...\n[OK]"
        return f"% Demo mode: '{command}' would run on the real router.\n(Connect to a real IR1101 to see real output.)"

    def _wan(self):
        st = "up" if self.wan_up else "down"
        rx = random.randint(4_000_000, 20_000_000) if self.wan_up else 0
        tx = random.randint(600_000, 3_000_000) if self.wan_up else 0
        return DEMO_WAN.format(
            st=st, rx=rx, tx=tx, rxp=rx // 7200, txp=tx // 3200,
            ip=self.in_pkts, ib=self.in_bytes, op=self.out_pkts, ob=self.out_bytes,
            clr=self.cleared or "3d04h",
        )

    def config(self, commands):
        time.sleep(0.6)
        if isinstance(commands, str):
            commands = commands.splitlines()
        return "Enter configuration commands, one per line.  End with CNTL/Z.\n" + \
            "\n".join(f"IR1101-DEMO(config)#{x}" for x in commands) + "\nIR1101-DEMO(config)#end\nIR1101-DEMO#"

    def save(self):
        return self.run("write memory")

    def clear_counters(self, interface):
        time.sleep(0.4)
        self.in_bytes = self.out_bytes = self.in_pkts = self.out_pkts = 0
        self.cleared = "00:00:00"
        return f'Clear "show interface" counters on this interface [confirm]\nIR1101-DEMO#'

    def reload(self, save_first=False, in_minutes=None):
        time.sleep(0.8)
        if in_minutes:
            self.reload_at = time.time() + int(in_minutes) * 60
            return (f"Reload scheduled in {in_minutes} minutes by admin on vty0\n"
                    "Proceed with reload? [confirm]\n(demo) Scheduled.")
        return ("System configuration has been modified. Save? [yes/no]: " + ("yes" if save_first else "no") +
                "\nProceed with reload? [confirm]\n(demo) Router is reloading... connection closed.")

    def cancel_reload(self):
        self.reload_at = None
        return "***\n*** --- SHUTDOWN ABORTED ---\n***"

    def ping(self, target, count=5, size=None, source=None):
        return self.run(f"ping {target} repeat {count}")

    def traceroute(self, target):
        return self.run(f"traceroute {target} numeric")

    def bounce_interface(self, interface):
        self.wan_up = False
        out = self.config([f"interface {interface}", "shutdown", "no shutdown"])
        threading.Timer(4, lambda: setattr(self, "wan_up", True)).start()
        return out + "\n(demo) WAN will come back up in a few seconds."

    def renew_dhcp(self, interface):
        time.sleep(0.5)
        return f"(demo) DHCP renew sent on {interface}. Lease: 10.44.18.207/24 from 10.44.18.1"

    def modem_reset(self, slot="0/1/0"):
        time.sleep(0.6)
        return f"(demo) Modem on Cellular{slot} reset. LTE link will return in ~60 seconds."


DEMO_VERSION = """Cisco IOS XE Software, Version 17.09.04a
Cisco IOS Software [Cupertino], ISR Software (ARMV8EL_LINUX_IOSD-UNIVERSALK9_IAS-M), Version 17.9.4a, RELEASE SOFTWARE (fc3)
ROM: IOS-XE ROMMON
IR1101-DEMO uptime is {uptime}
Uptime for this control processor is {uptime}
System returned to ROM by Reload Command
Last reload reason: Reload Command
System image file is "bootflash:ir1101-universalk9.17.09.04a.SPA.bin"
cisco IR1101-K9 (ARM64) processor with 2046583K/3071K bytes of memory.
Processor board ID FCW2445P0QX
4 FastEthernet interfaces
2 Gigabit Ethernet interfaces
1 Cellular interface
4096K bytes of non-volatile configuration memory.
4038592K bytes of physical memory.
"""

DEMO_WAN = """GigabitEthernet0/0/0 is {st}, line protocol is {st}
  Hardware is SGMII-1GE, address is 70b3.1792.6a10 (bia 70b3.1792.6a10)
  Description: *** WAN - ISP Fiber ***
  Internet address is 10.44.18.207/24
  MTU 1500 bytes, BW 1000000 Kbit/sec, DLY 10 usec,
     reliability 255/255, txload 1/255, rxload 3/255
  Encapsulation ARPA, loopback not set
  Keepalive set (10 sec)
  Full Duplex, 1000Mbps, link type is auto, media type is RJ45
  output flow-control is off, input flow-control is not supported
  ARP type: ARPA, ARP Timeout 04:00:00
  Last input 00:00:00, output 00:00:00, output hang never
  Last clearing of "show interface" counters {clr}
  Input queue: 0/375/12/0 (size/max/drops/flushes); Total output drops: 31
  Queueing strategy: fifo
  Output queue: 0/40 (size/max)
  30 second input rate {rx} bits/sec, {rxp} packets/sec
  30 second output rate {tx} bits/sec, {txp} packets/sec
     {ip} packets input, {ib} bytes, 0 no buffer
     Received 88213 broadcasts (0 IP multicasts)
     0 runts, 0 giants, 0 throttles
     4 input errors, 2 CRC, 0 frame, 0 overrun, 0 ignored
     0 watchdog, 0 multicast, 0 pause input
     {op} packets output, {ob} bytes, 0 underruns
     0 output errors, 0 collisions, 1 interface resets
"""

DEMO_BRIEF = """Interface              IP-Address      OK? Method Status                Protocol
GigabitEthernet0/0/0   10.44.18.207    YES DHCP   {g}
FastEthernet0/0/1      unassigned      YES unset  up                    up
FastEthernet0/0/2      unassigned      YES unset  down                  down
FastEthernet0/0/3      unassigned      YES unset  down                  down
FastEthernet0/0/4      unassigned      YES unset  administratively down down
GigabitEthernet0/0/5   unassigned      YES unset  down                  down
Cellular0/1/0          166.130.22.91   YES IPCP   up                    up
Cellular0/1/1          unassigned      YES NVRAM  administratively down down
Vlan1                  192.168.10.1    YES NVRAM  up                    up
Tunnel10               172.16.0.2      YES NVRAM  up                    up
"""

DEMO_RADIO = """Radio Power Mode = Online
LTE Rx Channel Number(PCC) = 5110
LTE Tx Channel Number(PCC) = 23110
LTE Band = 12
LTE Bandwidth = 10 MHz
Current RSSI = {rssi} dBm
Current RSRP = {rsrp} dBm
Current RSRQ = {rsrq} dB
Current SNR = {snr} dB
Physical Cell Id = 381
Number of nearby cells = 2
Radio Access Technology(RAT) Preference = AUTO
Radio Access Technology(RAT) Selected = LTE
"""

DEMO_NETWORK = """Current System Time = Fri Dec 4 14:52:10 2026
Current Service Status = Normal
Current Service = Packet switched
Current Roaming Status = Home
Network Selection Mode = Automatic
Network = AT&T
Mobile Country Code (MCC) = 310
Mobile Network Code (MNC) = 410
Packet switched domain(PS) state = Attached
"""

DEMO_ENV = """Number of Critical alarms:  0
Number of Major alarms:     0
Number of Minor alarms:     0

 Slot    Sensor       Current State       Reading
 ----    ------       -------------       -------
 R0      Temp: CPU     Normal              {t} Celsius
 R0      Temp: Inlet   Normal              36 Celsius
"""

DEMO_RUN = """Building configuration...

Current configuration : 4211 bytes
!
version 17.9
service timestamps debug datetime msec
service timestamps log datetime msec
service password-encryption
!
hostname IR1101-DEMO
!
interface GigabitEthernet0/0/0
 description *** WAN - ISP Fiber ***
 ip address dhcp
 ip nat outside
!
interface Cellular0/1/0
 ip address negotiated
 dialer in-band
 dialer-group 1
 pulse-time 1
 ip nat outside
!
interface Vlan1
 ip address 192.168.10.1 255.255.255.0
 ip nat inside
!
ip route 0.0.0.0 0.0.0.0 GigabitEthernet0/0/0 dhcp
ip route 0.0.0.0 0.0.0.0 Cellular0/1/0 250
!
line vty 0 4
 transport input ssh
!
end
"""

DEMO_LOG = """*Dec  4 14:21:07.118: %LINK-3-UPDOWN: Interface Cellular0/1/0, changed state to up
*Dec  4 14:21:08.120: %LINEPROTO-5-UPDOWN: Line protocol on Interface Cellular0/1/0, changed state to up
*Dec  4 14:30:44.902: %SEC_LOGIN-5-LOGIN_SUCCESS: Login Success [user: admin] [Source: 10.44.18.50] [localport: 22]
*Dec  4 14:41:12.551: %DHCP-6-ADDRESS_ASSIGN: Interface GigabitEthernet0/0/0 assigned DHCP address 10.44.18.207, mask 255.255.255.0
*Dec  4 14:47:03.004: %SYS-5-CONFIG_I: Configured from console by admin on vty0
"""

DEMO_ROUTE = """Codes: L - local, C - connected, S - static, R - RIP, M - mobile, B - BGP
Gateway of last resort is 10.44.18.1 to network 0.0.0.0

S*    0.0.0.0/0 [254/0] via 10.44.18.1
      10.0.0.0/8 is variably subnetted, 2 subnets, 2 masks
C        10.44.18.0/24 is directly connected, GigabitEthernet0/0/0
L        10.44.18.207/32 is directly connected, GigabitEthernet0/0/0
      172.16.0.0/16 is variably subnetted, 2 subnets, 2 masks
C        172.16.0.0/30 is directly connected, Tunnel10
      192.168.10.0/24 is variably subnetted, 2 subnets, 2 masks
C        192.168.10.0/24 is directly connected, Vlan1
"""

DEMO_TRACE = """Type escape sequence to abort.
Tracing the route to {t}
VRF info: (vrf in name/id, vrf out name/id)
  1 10.44.18.1 2 msec 1 msec 1 msec
  2 100.64.12.1 9 msec 8 msec 9 msec
  3 68.85.112.29 12 msec 11 msec 12 msec
  4 {t} 21 msec 20 msec 22 msec
"""
