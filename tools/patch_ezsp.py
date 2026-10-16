file_path = "/data/opt/alpine/opt/zigbee2mqtt/node_modules/zigbee-herdsman/dist/adapter/ezsp/driver/ezsp.js"

with open(file_path, "r", encoding="utf-8") as f:
    c = f.read()

# 1. Change ezspV = 4 to ezspV = 8
if "    ezspV = 4;" in c:
    c = c.replace("    ezspV = 4;", "    ezspV = 8;")
    print("Replaced ezspV = 4 with ezspV = 8")
elif "    ezspV = 8;" in c:
    print("ezspV is already 8")
else:
    print("Warning: ezspV not found!")

# 2. Fix version reference if present
c = c.replace(
    "if (result.protocolVersion !== version)",
    "if (result.protocolVersion !== this.ezspV)",
)
print("Fixed version reference")

with open(file_path, "w", encoding="utf-8") as f:
    f.write(c)

print("Patch complete.")
