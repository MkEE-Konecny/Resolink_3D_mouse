"""Fly through Resonite in desktop mode with a 3Dconnexion SpaceMouse, over ResoniteLink."""
import argparse
import ctypes
import json
import math
import socket
import struct
import sys
import time
from contextlib import closing

import hid
from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

ANNOUNCE_PORT = 12512  # Resonite broadcasts its ResoniteLink sessions here every 10 s
AXIS_MAX = 350  # raw SpaceMouse reading at full deflection
DEAD_ZONE = 15  # raw readings below this count as zero, so a resting hand does nothing
MOVE_CURVE = 3  # exponent: 1 is linear, higher is finer near the centre and steeper near the top
TURN_CURVE = 2


class LinkError(Exception):
    pass


# --- SpaceMouse ---------------------------------------------------------------------------------

class SpaceMouse:
    """Axes are x right, y towards you, z down, then the right-handed rotations about them."""

    def __init__(self):
        # Usage 1/8 is the HID "multi-axis controller", whatever the model.
        found = [d for d in hid.enumerate() if (d["usage_page"], d["usage"]) == (1, 8)]
        if not found:
            raise OSError("no SpaceMouse found")
        self.name = found[0]["product_string"]
        self.axes = [0.0] * 6
        self.pressed = False  # set when a button goes down, cleared by the user of this class
        self._button_down = False
        self._split = False  # older models send the rotation separately, as report 2
        self._device = hid.device()
        self._device.open_path(found[0]["path"])
        self._device.set_nonblocking(1)

    def poll(self, timeout_ms):
        """Wait up to timeout_ms for a report, then take in everything that is queued."""
        report = self._device.read(64, timeout_ms)
        while report:
            self._parse(bytes(report))
            report = self._device.read(64)

    def _parse(self, report):
        kind, data = report[0], report[1:]
        if kind == 1:
            count = 3 if self._split else min(len(data) // 2, 6)
            self._set_axes(0, count, data)
        elif kind == 2:
            self._split = True
            self._set_axes(3, 3, data)
        elif kind in (3, 28):  # bit field or, on newer firmware, list of button numbers
            down = any(data)
            self.pressed |= down and not self._button_down
            self._button_down = down

    def _set_axes(self, first, count, data):
        for i, raw in enumerate(struct.unpack_from(f"<{count}h", data), first):
            value = 0.0 if abs(raw) < DEAD_ZONE else max(-1.0, min(1.0, raw / AXIS_MAX))
            self.axes[i] = math.copysign(abs(value) ** (MOVE_CURVE if i < 3 else TURN_CURVE), value)

    def close(self):
        self._device.close()


# --- ResoniteLink -------------------------------------------------------------------------------

class Link:
    """Reads and writes the transform of one user over an open ResoniteLink connection."""

    def __init__(self, websocket, user_name=None):
        self._socket = websocket
        self._user, self._view = self._find_user(user_name)
        self._locomotion, self._noclip, self.speed = self._find_noclip()

    def _find_user(self, name):
        root, = self._batch(get_slot("Root", depth=1))
        users = [s for s in children(root) if slot_name(s).startswith("User")]
        if name:
            users = [s for s in users if name.lower() in slot_name(s).lower()]
        if len(users) != 1:
            names = ", ".join(slot_name(s) for s in users) or "none"
            raise LinkError(f"need exactly one matching user, found: {names} (see --user)")
        # The view is where the audio listener is. The Head slot also has the avatar's idle sway.
        for slot in children(users[0]):
            if slot_name(slot) == "ListenerRoot":
                return users[0]["id"], slot["id"]
        raise LinkError("the user has no ListenerRoot slot")

    def _find_noclip(self):
        """Return the user's locomotion controller, and the index and speed of its Noclip module."""
        user, = self._batch(get_slot(self._user))
        for component in user["components"]:
            if component["componentType"].endswith(".LocomotionController"):
                controller, = self._batch(get_component(component["id"]))
                ids = [m["targetId"] for m in controller["members"]["LocomotionModules"]["elements"]]
                modules = self._batch(*(get_component(i) for i in ids if i))
                for module in modules:
                    if module["componentType"].endswith(".NoclipLocomotion"):
                        speed = module["members"]["MaxSpeed"]["value"]
                        return controller["id"], ids.index(module["id"]), speed
        raise LinkError("this world has no Noclip locomotion")

    def use_noclip(self):
        """Switch the user to Noclip, since the other modes fight the SpaceMouse."""
        self._batch({"$type": "updateComponent", "data": {
            "id": self._locomotion,
            "members": {"ActiveModuleIndex": {"$type": "int", "value": self._noclip}}}})

    def read(self):
        """Return the user and view slots."""
        return self._batch(get_slot(self._user), get_slot(self._view))

    def move(self, position, rotation):
        """Move the user, then return the user and view slots. Takes one Resonite frame."""
        update = {"$type": "updateSlot", "data": {
            "id": self._user,
            "position": {"$type": "float3", "value": dict(zip("xyz", position))},
            "rotation": {"$type": "floatQ", "value": dict(zip("xyzw", rotation))}}}
        return self._batch(update, get_slot(self._user), get_slot(self._view))[1:]

    def _batch(self, *operations):
        self._socket.send(json.dumps({"$type": "dataModelOperationBatch", "operations": operations}))
        reply = json.loads(self._socket.recv(timeout=10))
        for response in [reply, *(reply.get("responses") or [])]:
            if not response["success"]:
                raise LinkError(response["errorInfo"])
        return [response.get("data") for response in reply["responses"]]


def get_slot(slot_id, depth=0):
    return {"$type": "getSlot", "slotId": slot_id, "depth": depth, "includeComponentData": False}


def get_component(component_id):
    return {"$type": "getComponent", "componentId": component_id}


def children(slot):
    return slot.get("children") or []


def slot_name(slot):
    return slot["name"]["value"] or ""


def vector(slot, field):
    value = slot[field]["value"]
    return tuple(value[k] for k in "xyzw" if k in value)


def discover():
    """Wait for a ResoniteLink announcement and return its port."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("", ANNOUNCE_PORT))
        listener.settimeout(1)  # keeps Ctrl+C working
        while True:
            try:
                session = json.loads(listener.recv(65536))
            except (TimeoutError, ValueError):
                continue
            if session.get("linkPort", 0) > 0:
                print(f"Found world: {session.get('sessionName')}")
                return session["linkPort"]


# --- Navigation (x right, y up, z forward; quaternions are x, y, z, w) --------------------------

def multiply(a, b):
    ax, ay, az, aw = a
    bx, by, bz, bw = b
    return (aw * bx + ax * bw + ay * bz - az * by,
            aw * by - ax * bz + ay * bw + az * bx,
            aw * bz + ax * by - ay * bx + az * bw,
            aw * bw - ax * bx - ay * by - az * bz)


def conjugate(q):
    return -q[0], -q[1], -q[2], q[3]


def rotate(q, v):
    return multiply(multiply(q, (*v, 0.0)), conjugate(q))[:3]


def from_vector(x, y, z):
    """Rotation about the axis (x, y, z), by its length in radians."""
    angle = math.hypot(x, y, z)
    k = math.sin(angle / 2) / angle if angle else 0.0
    return x * k, y * k, z * k, math.cos(angle / 2)


def heading(q):
    """How far q turns to the right, seen from above."""
    x, _, z = rotate(q, (0.0, 0.0, 1.0))
    return math.atan2(x, z)


def navigate(user, view, axes, step, turn, upright=False):
    """Return the user's new position and rotation.

    The mouse look is part of the view, so the view is turned by turning the user around it.
    step is the distance and turn the angle covered at full deflection.
    """
    rotation, view_rotation = vector(user, "rotation"), vector(view, "rotation")
    scale = vector(user, "scale")[1]
    offset = [scale * c for c in vector(view, "position")]
    old_view = multiply(rotation, view_rotation)

    right, back, down, tilt_back, tilt_left, twist_right = axes
    motion = rotate(old_view, (right * step * scale, -down * step * scale, -back * step * scale))
    if upright:
        new_rotation = from_vector(0.0, heading(old_view) - heading(view_rotation), 0.0)
    else:
        # The view slot can lag a frame, so apply the change to the user instead of setting the view.
        change = from_vector(-tilt_back * turn, twist_right * turn, tilt_left * turn)
        new_view = multiply(old_view, change)
        new_rotation = multiply(multiply(new_view, conjugate(old_view)), rotation)

    length = math.hypot(*new_rotation)  # stops rounding errors from building up
    new_rotation = [c / length for c in new_rotation]
    position = [p + a - b + m for p, a, b, m in zip(
        vector(user, "position"), rotate(rotation, offset), rotate(new_rotation, offset), motion)]
    return position, new_rotation


# --- Daemon -------------------------------------------------------------------------------------

def resonite_focused():
    """True if Resonite is the foreground window (always True outside Windows)."""
    if sys.platform != "win32":
        return True
    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    user32.GetForegroundWindow.restype = ctypes.c_void_p
    kernel32.OpenProcess.restype = ctypes.c_void_p
    pid = ctypes.c_ulong()
    user32.GetWindowThreadProcessId(ctypes.c_void_p(user32.GetForegroundWindow()), ctypes.byref(pid))
    process = ctypes.c_void_p(kernel32.OpenProcess(0x1000, False, pid))  # QUERY_LIMITED_INFORMATION
    path = ctypes.create_unicode_buffer(1024)
    size = ctypes.c_ulong(len(path))
    kernel32.QueryFullProcessImageNameW(process, 0, path, ctypes.byref(size))
    kernel32.CloseHandle(process)
    return path.value.lower().endswith("renderite.renderer.exe")


def fly(mouse, link, speed, turn_speed):
    slots = None  # None while idle; then nothing is sent
    noclip = False  # set once per push, so you can still pick another mode in between
    last = 0.0
    while True:
        mouse.poll(0 if slots else 100)
        if not (any(mouse.axes) or mouse.pressed) or not resonite_focused():
            mouse.pressed = False
            slots = None
            noclip = False
            continue
        if any(mouse.axes) and not noclip:
            link.use_noclip()
            noclip = True
        if slots is None:
            slots = link.read()
            last = time.perf_counter()
        now = time.perf_counter()
        seconds = min(now - last, 0.1)
        last = now
        pose = navigate(*slots, mouse.axes, speed * seconds, turn_speed * seconds, mouse.pressed)
        mouse.pressed = False
        slots = link.move(*pose)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, help="ResoniteLink port (default: found automatically)")
    parser.add_argument("--user", help="part of your user name, if the world has several users")
    parser.add_argument("--speed", type=float, help="top speed in m/s (default: your Noclip speed in Resonite)")
    parser.add_argument("--turn", type=float, default=90, help="top turn rate in deg/s (default: 90)")
    args = parser.parse_args()

    last_error = None
    while True:
        try:
            with closing(SpaceMouse()) as mouse:
                url = f"ws://localhost:{args.port or discover()}"
                with connect(url, compression=None, max_size=None) as websocket:
                    link = Link(websocket, args.user)
                    print(f"Connected: {mouse.name}. Press Ctrl+C to quit.")
                    last_error = None
                    fly(mouse, link, args.speed or link.speed, math.radians(args.turn))
        except (OSError, WebSocketException, LinkError) as error:
            if str(error) != last_error:
                last_error = str(error)
                print(f"Waiting: {error}")
            time.sleep(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
