import os

# 1. Patch dist/state.js
state_path = "/data/opt/alpine/opt/zigbee2mqtt/dist/state.js"
if os.path.exists(state_path):
    with open(state_path, "r", encoding="utf-8") as f:
        s = f.read()

    old_exists = """    exists(entity) {
        return this.state[entity.ID] !== undefined;
    }
    get(entity) {
        return this.state[entity.ID] || {};
    }"""

    new_exists = """    exists(entity) {
        if (!entity || !entity.ID) return false;
        return this.state[entity.ID] !== undefined;
    }
    get(entity) {
        if (!entity || !entity.ID) return {};
        return this.state[entity.ID] || {};
    }"""

    if old_exists in s:
        s = s.replace(old_exists, new_exists)
        with open(state_path, "w", encoding="utf-8") as f:
            f.write(s)
        print("Patched state.js exists and get null-guards")
    else:
        print("state.js already patched or old_exists not found")

# 2. Patch dist/zigbee.js iterators
zigbee_path = "/data/opt/alpine/opt/zigbee2mqtt/dist/zigbee.js"
if os.path.exists(zigbee_path):
    with open(zigbee_path, "r", encoding="utf-8") as f:
        z = f.read()

    old_iter = """    *devicesAndGroupsIterator(devicePredicate, groupPredicate) {
        for (const device of this.herdsman.getDevicesIterator(devicePredicate)) {
            yield this.resolveDevice(device.ieeeAddr);
        }
        for (const group of this.herdsman.getGroupsIterator(groupPredicate)) {
            yield this.resolveGroup(group.groupID);
        }
    }"""

    new_iter = """    *devicesAndGroupsIterator(devicePredicate, groupPredicate) {
        for (const device of this.herdsman.getDevicesIterator(devicePredicate)) {
            const r = this.resolveDevice(device.ieeeAddr);
            if (r) yield r;
        }
        for (const group of this.herdsman.getGroupsIterator(groupPredicate)) {
            const g = this.resolveGroup(group.groupID);
            if (g) yield g;
        }
    }"""

    if old_iter in z:
        z = z.replace(old_iter, new_iter)
        with open(zigbee_path, "w", encoding="utf-8") as f:
            f.write(z)
        print("Patched zigbee.js devicesAndGroupsIterator")
    else:
        print("zigbee.js iterators already patched or old_iter not found")

print("Patch complete.")
