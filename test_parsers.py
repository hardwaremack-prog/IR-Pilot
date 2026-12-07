import cisco
d = cisco.DemoSession()
w = cisco.parse_interface(d.run("show interfaces GigabitEthernet0/0/0"))
print({k: w[k] for k in ("name","status","protocol","ip","speed","duplex","in_bytes","out_bytes","in_errors","crc","in_drops","out_drops","last_clear","mac","description")})
print(cisco.parse_version(d.run("show version")))
print(cisco.parse_ip_brief(d.run("show ip interface brief"))[:3], len(cisco.parse_ip_brief(d.run("show ip interface brief"))))
print(cisco.parse_cpu(d.run("show processes cpu | include CPU")), cisco.parse_memory(d.run("show processes memory")))
print(cisco.parse_cellular(d.run("show cellular 0/1/0 radio"), d.run("show cellular 0/1/0 network")))
print(cisco.parse_temps(d.run("show environment")), cisco.parse_ping(d.run("ping 8.8.8.8 repeat 5")))
# real-world style variants
real = '''GigabitEthernet0/0/0 is administratively down, line protocol is down
  Internet address is 192.0.2.5/30
  Full-duplex, 100Mb/s, link type is auto, media type is RJ45
  5 minute input rate 0 bits/sec, 0 packets/sec
     12 packets input, 1500 bytes, 0 no buffer
     0 input errors, 0 CRC, 0 frame
     3 packets output, 180 bytes, 0 underruns'''
r = cisco.parse_interface(real); print(r["status"], r["duplex"], r["speed"], r["in_bytes"], r["out_bytes"])
print(cisco.parse_ping("Success rate is 0 percent (0/5)"))
