#!/usr/bin/env python3
"""Set the clock on any WWD-n watch in range, then exit.

Run by wwd-time-sync.timer on an always-on Raspberry Pi. The watch loses its
clock when its battery dies; this puts it back without anyone noticing.

Exit status: 0 = synced, or no watch in range; 1 = something went wrong.
"""

import os
import struct
import subprocess
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import dbus

from common import ble_client as ble

SCAN_SECS = 15
ATTEMPTS = 3
# The firmware refreshes the status packet about every 9 s, not on each read.
CONFIRM_SECS = 15


def host_clock_synced():
    """A Pi without internet can boot with a stale clock; never pass that on."""
    out = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                         capture_output=True, text=True, timeout=10)
    return out.stdout.strip() == "yes"


def scan(bus):
    """Return {path: address} for watches advertising right now.

    BlueZ remembers devices that are long gone, so being listed is not enough.
    RSSI is only present on devices heard during the current scan.
    """
    adapter = dbus.Interface(bus.get_object(ble.BLUEZ, ble._adapter_path(bus)),
                             ble.ADAPTER_IFACE)
    adapter.SetDiscoveryFilter({"Transport": "le"})
    adapter.StartDiscovery()
    found = {}
    try:
        deadline = time.time() + SCAN_SECS
        while time.time() < deadline:
            for path, ifaces in ble._managed(bus).items():
                dev = ifaces.get(ble.DEVICE_IFACE)
                if dev and "RSSI" in dev and str(dev.get("Alias", "")) == ble.DEVICE_NAME:
                    found[path] = str(dev["Address"])
            time.sleep(1)
    finally:
        try:
            adapter.StopDiscovery()
        except dbus.DBusException:
            pass
    return found


def sync(bus, path):
    """Set one watch's clock. The watch allows a single connection, so always
    disconnect, whatever happens."""
    try:
        ble.connect(bus, path)
        status = ble.find_chrc(bus, path, ble.UUID_STATUS)
        chrc = ble.find_chrc(bus, path, ble.UUID_TIME)
        before = ble.decode_status(status.ReadValue({}))

        # The watch only takes whole seconds, so write as one begins.
        target = int(time.time()) + 1
        epoch = ble.local_wallclock_epoch(target)
        if epoch < ble.MIN_EPOCH:
            raise RuntimeError(f"host clock is before 2025 ({epoch})")
        time.sleep(max(0, target - time.time()))
        chrc.WriteValue([dbus.Byte(b) for b in struct.pack("<I", epoch)], {})

        deadline = time.time() + CONFIRM_SECS
        while not ble.decode_status(status.ReadValue({}))["time_valid"]:
            if time.time() > deadline:
                raise RuntimeError("watch accepted the time but still reports its clock unset")
            time.sleep(2)
        return epoch, before
    finally:
        ble.disconnect(bus, path)


def main():
    if not host_clock_synced():
        print("this machine's clock is not synced to the internet; not touching the watch")
        return 1

    bus = ble._bus()
    try:
        watches = scan(bus)
    except (dbus.DBusException, RuntimeError) as e:
        print(f"Bluetooth scan failed: {e}")
        return 1
    if not watches:
        print("no watch in range")
        return 0

    failed = False
    for path, address in watches.items():
        for attempt in range(1, ATTEMPTS + 1):
            try:
                epoch, before = sync(bus, path)
            except (dbus.DBusException, RuntimeError, TimeoutError) as e:
                print(f"{address}: attempt {attempt}/{ATTEMPTS} failed: {e}")
                time.sleep(2)
                continue
            # gmtime() is right here: the value is a wall clock, see ble_client.py.
            shown = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(epoch))
            note = "" if before["time_valid"] else " (its clock had been lost)"
            print(f"{address}: set to {shown} {time.strftime('%Z')}{note}, "
                  f"battery {before['batt_mv']} mV, up {before['uptime_s']} s")
            break
        else:
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
